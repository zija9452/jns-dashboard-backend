from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Dict, Optional
import uuid
import json
import base64
from datetime import datetime, date, timezone, timedelta

PKT = timezone(timedelta(hours=5))  # Pakistan Standard Time = UTC+5

def pkt_now() -> datetime:
    return datetime.now(timezone.utc).astimezone(PKT)
from decimal import Decimal
from sqlalchemy import select, func, and_
import logging

from ..database.database import get_db
from ..config.branches import doc_prefix, this_branch
from ..models.invoice import Invoice, InvoiceRead, InvoiceCreate, InvoiceUpdate, InvoiceStatus
from ..models.product import Product
from ..models.customer import Customer
from ..models.salesman import Salesman
from ..models.user import User
from ..models.daily_cash import DailyCash, DailyCashCreate, DailyCashUpdate
from ..models.stock_entry import StockEntry, StockEntryType
from ..models.payment_proof import PaymentProof, SOURCE_WALKIN
from .payment_proof import new_payment_entry, proof_for_payment, delete_invoice_proofs
from .cash_deposit import _delete_cloudinary as delete_proof_cloudinary
from ..utils.firestore_signals import publish_signals, PAYMENTS_REVIEW_SIGNAL, PAYMENTS_CASHIER_SIGNAL
from ..auth.session_auth import get_current_user_from_session, admin_required_from_session, cashier_required_from_session, employee_required_from_session, admin_cashier_employee_required_from_session
from ..utils.batch_barcode import search_term_for
from ..utils.product_search import product_search
from ..models.batch import ProductBatch
from ..services.batch_service import product_batch_label

router = APIRouter()

@router.post("/walkin-invoices")
async def create_walkin_invoice(
    request_data: dict,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Create a new invoice for walk-in customer with immediate payment
    All products selected and paid in full at time of purchase
    """
    # Extract data from request body
    order_items = request_data.get('items', [])
    customer_id = request_data.get('customer_id')
    salesman_id = request_data.get('salesman_id')
    payment_method = request_data.get('payment_method', 'cash')
    
    # Get date from frontend, combine with current PKT time
    payment_date_str = request_data.get('payment_date', pkt_now().isoformat())

    # Parse date and combine with current PKT time
    selected_date = datetime.fromisoformat(payment_date_str).date()
    current_time_pkt = pkt_now().time()
    payment_date = datetime.combine(selected_date, current_time_pkt)

    manual_discount = float(request_data.get('manual_discount', 0))
    notes = request_data.get('notes', '')
    idempotency_key = request_data.get('idempotency_key')

    # If this exact create attempt already succeeded (client retried after losing
    # the response, e.g. internet dropped or the page was refreshed), return the
    # existing invoice instead of creating a duplicate one / deducting stock again.
    if idempotency_key:
        existing_result = await db.execute(
            select(Invoice).where(Invoice.idempotency_key == idempotency_key)
        )
        existing_invoice = existing_result.scalar_one_or_none()
        if existing_invoice:
            # Proof of an online payment, so a retry can still upload its screenshot
            existing_proof_id = (await db.execute(
                select(PaymentProof.id).where(PaymentProof.invoice_id == existing_invoice.id).limit(1)
            )).scalar_one_or_none()
            return {
                "invoice_id": str(existing_invoice.id),
                "invoice_no": existing_invoice.invoice_no,
                "proof_id": str(existing_proof_id) if existing_proof_id else None,
            }

    # Validate that order items exist
    if not order_items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order items are required"
        )

    # Validate customer if provided
    customer_name = "Walk-in Customer"
    if customer_id:
        customer_result = await db.execute(select(Customer).where(Customer.id == customer_id))
        customer = customer_result.scalar_one_or_none()
        if not customer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Customer with ID '{customer_id}' not found"
            )
        customer_name = customer.name  # Use 'name' attribute from Customer model

    # Validate salesman if provided
    if salesman_id:
        salesman_result = await db.execute(select(Salesman).where(Salesman.id == salesman_id))
        salesman = salesman_result.scalar_one_or_none()
        if not salesman:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Salesman with ID '{salesman_id}' not found"
            )

    # Process each order item and update inventory
    items_list = []
    sold_items_for_stock_entry = []  # collect for StockEntry(OUT) creation after invoice_no is known
    total_amount = Decimal('0')  # Total before discounts (this is the original total)
    total_discount = 0.0  # Total discount amount

    for item in order_items:
        # Validate required fields
        pro_name = item.get('pro_name')
        if not pro_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Product name is required for each item"
            )

        quantity = int(item.get('pro_quantity', 0))
        if quantity <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Product quantity must be positive"
            )

        unit_price = float(item.get('unit_price', 0))
        if unit_price < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unit price cannot be negative"
            )

        discount = float(item.get('discount', 0))
        if discount < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Discount cannot be negative"
            )

        # The line picked: a batch (its own barcode / stock) or the product's stock
        # outside batches ("Old Stock"). Older clients send only the name.
        # with_for_update() locks the rows so concurrent requests can't read stale stock
        product_batch = None
        if item.get('product_batch_id'):
            product_batch = (await db.execute(
                select(ProductBatch).where(ProductBatch.id == uuid.UUID(str(item['product_batch_id']))).with_for_update()
            )).scalar_one_or_none()
            if not product_batch:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Batch of '{pro_name}' not found"
                )
            product_statement = select(Product).where(Product.id == product_batch.product_id)
        else:
            product_statement = select(Product).where(Product.name == pro_name)
        product_result = await db.execute(product_statement.with_for_update())
        product = product_result.scalar_one_or_none()
        if not product:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product '{pro_name}' not found in inventory"
            )

        # Check if sufficient inventory is available in the picked line
        if product_batch:
            available = product_batch.stock_level or 0
            line_name = f"{pro_name} ({product_batch.barcode})"
        else:
            in_batches = (await db.execute(
                select(func.coalesce(func.sum(ProductBatch.stock_level), 0))
                .where(ProductBatch.product_id == product.id)
            )).scalar() or 0
            available = (product.stock_level or 0) - in_batches
            line_name = pro_name
        if available < quantity:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Insufficient stock for product '{line_name}'. Available: {available}, Requested: {quantity}"
            )
        # The batch's shop cost (last warehouse invoice rate), else the product's
        if product_batch:
            cost_price = product_batch.shop_cost if product_batch.shop_cost is not None else product_batch.cost
        else:
            cost_price = product.cost_price

        # Calculate total for this item (before discount)
        item_total_before_discount = quantity * unit_price
        # Calculate discount for this item
        item_discount = discount
        # Calculate final price after discount
        item_total_after_discount = item_total_before_discount - item_discount
        if item_total_after_discount < 0:
            item_total_after_discount = 0  # Prevent negative totals

        # Create item object
        item_obj = {
            "product_name": str(pro_name),
            "product_id": str(product.id),  # Include product ID for reference
            "quantity": quantity,
            "unit_price": unit_price,
            "total_price": item_total_before_discount,  # Price before discount
            "discount": item_discount,
            "cat_name": str(item.get('cat_name', '')),
            "cost_price": float(cost_price) if cost_price else 0.0,  # Store cost price
        }
        if product_batch:
            # Kept in the record (refund / reports), never printed on the bill
            item_obj.update({
                "product_batch_id": str(product_batch.id),
                "batch_barcode": product_batch.barcode,
                "batch_label": await product_batch_label(db, product_batch),
            })
        items_list.append(item_obj)
        total_amount += Decimal(str(item_total_before_discount))
        total_discount += item_discount

        # Update product inventory - decrease stock by the sold quantity
        new_stock_level = product.stock_level - quantity
        if new_stock_level < 0:
            new_stock_level = 0  # Don't allow negative stock
        product.stock_level = new_stock_level
        if product_batch:
            product_batch.stock_level = (product_batch.stock_level or 0) - quantity
            product_batch.updated_at = datetime.now()
            db.add(product_batch)

        # Collect for StockEntry(OUT) — created after invoice_no is known below
        sold_items_for_stock_entry.append({
            "product_id": product.id,
            "qty": quantity,
            "cost_price": cost_price,
            "product_batch_id": product_batch.id if product_batch else None,
        })
        # No commit here — committed atomically with the invoice below

    # Add manual discount to total discount
    total_discount += manual_discount

    # For immediate payment invoices, amount paid equals total amount minus discount
    amount_paid = total_amount - Decimal(str(total_discount))

    # Generate unique invoice number with database-level locking for concurrency safety
    # Use database advisory lock to prevent race conditions
    lock_result = await db.execute(select(func.pg_advisory_lock(123459)))

    try:
        # Find the highest invoice number globally and increment the sequence
        prefix_pattern = doc_prefix("SIN") + "%"  # Walk-In Invoice prefix
        statement = select(Invoice.invoice_no).where(
            Invoice.invoice_no.like(prefix_pattern)
        ).order_by(
            # Numeric max: longer number first, so e.g. SIN-10000 beats SIN-9999
            func.length(Invoice.invoice_no).desc(), Invoice.invoice_no.desc()
        ).limit(1)
        result = await db.execute(statement)
        max_invoice_no = result.scalar_one_or_none()

        if max_invoice_no:
            # Extract the sequence number from existing format like "SIN-001"
            try:
                parts = max_invoice_no.split("-")
                if len(parts) >= 2:
                    existing_seq = parts[-1]  # Get the last part (sequence number)
                    if existing_seq.isdigit():
                        next_seq = int(existing_seq) + 1
                        seq_number = f"{next_seq:04d}"  # Format as 4-digit sequence (0001, 0002, etc.)
                    else:
                        seq_number = "0001"  # Default if parsing fails
                else:
                    seq_number = "0001"  # Default if format doesn't match expected pattern
            except:
                seq_number = "0001"  # Default if any error
        else:
            seq_number = "0001"  # Start with 001 if no invoices exist

        invoice_no = f"{doc_prefix('SIN')}{seq_number}"

        # Double-check for uniqueness in case of race conditions and increment if needed
        counter = 0
        while counter < 100:  # Safety check to avoid infinite loop
            check_statement = select(Invoice).where(Invoice.invoice_no == invoice_no)
            check_result = await db.execute(check_statement)
            existing_invoice = check_result.scalar_one_or_none()

            if existing_invoice:
                # Invoice number exists, increment and try again
                next_seq_int = int(seq_number) + 1
                seq_number = f"{next_seq_int:04d}"
                invoice_no = f"{doc_prefix('SIN')}{seq_number}"
                counter += 1
            else:
                break  # Found a unique number

        if counter >= 100:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Could not generate unique invoice number"
            )

        # Create OUT stock entries — ref=invoice_no so every sale is traceable
        for si in sold_items_for_stock_entry:
            stock_out_entry = StockEntry(
                product_id=si["product_id"],
                qty=si["qty"],
                cost_price=si["cost_price"],
                type=StockEntryType.SALE,
                location="Sale",
                ref=invoice_no,
                product_batch_id=si["product_batch_id"],
                created_at=payment_date,  # Picker date, so back-dated sales land on that day in stock reports
            )
            db.add(stock_out_entry)

        # Payment entry with an id, so an online payment's screenshot proof can point at it
        payment_entry = new_payment_entry(
            amount_paid, payment_method,
            payment_date.isoformat() if hasattr(payment_date, 'isoformat') else str(payment_date),
            "Full payment at invoice creation",
        )

        # Create invoice object
        invoice_obj = Invoice(
            invoice_no=invoice_no,
            customer_id=customer_id if customer_id else None,
            customer_name=customer_name,
            salesman_id=salesman_id if salesman_id else None,
            items=json.dumps(items_list),
            totals=json.dumps({
                "subtotal": float(total_amount),
                "tax": 0.0,
                "discount": float(total_discount),
                "total": float(total_amount),
                "amount_paid": float(amount_paid),
                "balance_due": 0.0,
                "payment_status": "paid"
            }),
            total_amount=Decimal(str(total_amount)),
            amount_paid=Decimal(str(amount_paid)),
            payment_status="paid",
            payments_history=json.dumps([payment_entry]),
            discounts=Decimal(str(total_discount)),
            payment_method=payment_method,
            payment_date=payment_date,  # Payment date
            notes=notes,
            created_by=current_user.id,
            idempotency_key=idempotency_key
        )
        
        # Add to database
        db.add(invoice_obj)
        # Online payment (Easypaisa / bank) -> proof, MISSING until a screenshot is uploaded
        proof = proof_for_payment(invoice_obj, payment_entry, current_user, SOURCE_WALKIN) if float(amount_paid) > 0 else None
        if proof:
            db.add(proof)
        await db.commit()
        await db.refresh(invoice_obj)
        if proof:
            await publish_signals(PAYMENTS_REVIEW_SIGNAL, PAYMENTS_CASHIER_SIGNAL)  # pay slip not attached yet

        # Update daily_cash sales_amount for the payment date (payment method-wise)
        # Use amount_paid (actual amount received) instead of total_amount
        payment_date_obj = payment_date.date() if hasattr(payment_date, 'date') else payment_date
        daily_cash_result = await db.execute(select(DailyCash).where(DailyCash.date == payment_date_obj))
        daily_cash = daily_cash_result.scalar_one_or_none()

        # Map payment_method to column names
        payment_method_lower = payment_method.lower() if payment_method else 'cash'

        if daily_cash:
            # Update the specific payment method's sales with actual amount paid
            if payment_method_lower == 'cash':
                daily_cash.cash_sales = daily_cash.cash_sales + Decimal(str(amount_paid))
            elif payment_method_lower == 'easypaisa zohaib':
                daily_cash.easypaisa_zohaib_sales = daily_cash.easypaisa_zohaib_sales + Decimal(str(amount_paid))
            elif payment_method_lower == 'easypaisa yasir':
                daily_cash.easypaisa_yasir_sales = daily_cash.easypaisa_yasir_sales + Decimal(str(amount_paid))
            elif payment_method_lower == 'faysal bank':
                daily_cash.bank_sales = daily_cash.bank_sales + Decimal(str(amount_paid))
            else:
                # Default to cash for unknown methods
                daily_cash.cash_sales = daily_cash.cash_sales + Decimal(str(amount_paid))

            # Always update total_sales with actual amount paid
            daily_cash.total_sales = daily_cash.total_sales + Decimal(str(amount_paid))
            daily_cash.updated_at = date.today()
            await db.commit()
        else:
            # If no daily_cash record exists for that date, create one with just sales
            new_daily_cash = DailyCash(
                date=payment_date_obj,
                cash_sales=Decimal(str(amount_paid)) if payment_method_lower == 'cash' else 0.00,
                easypaisa_zohaib_sales=Decimal(str(amount_paid)) if payment_method_lower == 'easypaisa zohaib' else 0.00,
                easypaisa_yasir_sales=Decimal(str(amount_paid)) if payment_method_lower == 'easypaisa yasir' else 0.00,
                bank_sales=Decimal(str(amount_paid)) if payment_method_lower == 'faysal bank' else 0.00,
                total_sales=Decimal(str(amount_paid)),
                created_at=date.today(),
                updated_at=date.today()
            )
            db.add(new_daily_cash)
            await db.commit()

        # PDF is generated on demand via GET /walkin-invoices/{invoice_id}/receipt,
        # not here — keeps this create request small so the "response lost in
        # transit" window is as short as possible.
        return {"invoice_id": str(invoice_obj.id), "invoice_no": invoice_no, "proof_id": str(proof.id) if proof else None}
    finally:
        # Release the advisory lock
        unlock_result = await db.execute(select(func.pg_advisory_unlock(123459)))


@router.get("/walkin-invoices/{invoice_id}")
async def get_walkin_invoice(
    invoice_id: str,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Get specific walk-in invoice by ID
    """
    try:
        invoice_uuid = uuid.UUID(invoice_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid invoice ID format"
        )

    statement = select(Invoice).where(Invoice.id == invoice_uuid)
    result = await db.execute(statement)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found"
        )

    # Parse JSON fields for response
    try:
        items_data = json.loads(invoice.items)
    except:
        items_data = []

    try:
        totals_data = json.loads(invoice.totals)
    except:
        totals_data = {}

    return {
        "invoice_id": str(invoice.id),
        "invoice_no": invoice.invoice_no,
        # NOTE: No customer_id for walk-in invoices since they are from walk-in customers without accounts
        "customer_name": invoice.customer_name,  # Name of walk-in customer
        # NOTE: No salesman_id for walk-in invoices since they are direct sales
        "items": items_data,
        "totals": totals_data,
        "total_amount": float(invoice.total_amount),
        "amount_paid": float(invoice.amount_paid),
        "balance_due": float(invoice.balance_due),
        "payment_status": invoice.payment_status,  # Will be "paid" for immediate payment
        "taxes": float(invoice.taxes),
        "discounts": float(invoice.discounts) if invoice.discounts else 0.0,
        "status": invoice.status.value if hasattr(invoice.status, 'value') else invoice.status,
        "payment_method": invoice.payment_method,  # Shows payment method (cash, card, etc.)
        "notes": invoice.notes or "",
        "created_by": str(invoice.created_by),
        "created_at": invoice.created_at.isoformat(),
        "updated_at": invoice.updated_at.isoformat()
        # NOTE: Removed payments_history for simplicity in walk-in invoices
    }


@router.put("/walkin-invoices/{invoice_id}")
async def update_walkin_invoice(
    invoice_id: str,
    invoice_update: InvoiceUpdate,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Update existing walk-in invoice
    """
    try:
        invoice_uuid = uuid.UUID(invoice_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid invoice ID format"
        )

    statement = select(Invoice).where(Invoice.id == invoice_uuid)
    result = await db.execute(statement)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found"
        )

    # Update fields if provided
    update_data = invoice_update.dict(exclude_unset=True)
    for field, value in update_data.items():
        if hasattr(invoice, field):
            setattr(invoice, field, value)

    # Update timestamp
    invoice.updated_at = datetime.now()

    await db.commit()
    await db.refresh(invoice)

    return {
        "success": True,
        "message": "Invoice updated successfully",
        "invoice_id": str(invoice.id)
    }


@router.delete("/walkin-invoices/{invoice_id}")
async def delete_walkin_invoice(
    invoice_id: str,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Delete walk-in invoice by ID. Undoes everything the sale did, in one transaction:
    - stock back (product and batch),
    - the sale's stock entries (type SALE, ref = invoice no) removed, so stock reports match,
    - the amount taken out of that day's Daily Cash (same column the sale added to),
    - its payment proofs (pay slips) removed.
    A bill with a refund cannot be deleted (delete the refund first).
    """
    try:
        invoice_uuid = uuid.UUID(invoice_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid invoice ID format"
        )

    statement = select(Invoice).where(Invoice.id == invoice_uuid).with_for_update()
    result = await db.execute(statement)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found"
        )

    from ..models.refund import Refund
    refund_count = (await db.execute(
        select(func.count()).select_from(Refund).where(Refund.invoice_id == invoice.id)
    )).scalar() or 0
    if refund_count:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{invoice.invoice_no} has a refund. Delete the refund first."
        )

    try:
        # 1. Stock back: by product id (name for old bills without it)
        for item in json.loads(invoice.items or "[]"):
            quantity_sold = item.get('quantity', 0)
            if not quantity_sold:
                continue
            product = None
            if item.get('product_id'):
                try:
                    product = await db.get(Product, uuid.UUID(str(item['product_id'])))
                except ValueError:
                    product = None
            if product is None and item.get('product_name'):
                product = (await db.execute(
                    select(Product).where(Product.name == item['product_name'])
                )).scalar_one_or_none()
            if product is None:
                logging.warning(f"Delete {invoice.invoice_no}: product '{item.get('product_name')}' not found, stock not restored")
                continue
            product.stock_level += quantity_sold
            db.add(product)
            # A batch sale goes back into that batch
            if item.get('product_batch_id'):
                product_batch = await db.get(ProductBatch, uuid.UUID(str(item['product_batch_id'])))
                if product_batch:
                    product_batch.stock_level = (product_batch.stock_level or 0) + quantity_sold
                    db.add(product_batch)

        # 2. The sale's stock entries
        from sqlalchemy import delete as sa_delete
        await db.execute(sa_delete(StockEntry).where(
            StockEntry.ref == invoice.invoice_no, StockEntry.type == StockEntryType.SALE
        ))

        # 3. Daily Cash: same date and column the sale added to (see create)
        amount = Decimal(str(invoice.amount_paid or 0))
        if amount > 0 and invoice.payment_date:
            pay_date = invoice.payment_date.date() if hasattr(invoice.payment_date, 'date') else invoice.payment_date
            daily_cash = (await db.execute(
                select(DailyCash).where(DailyCash.date == pay_date).with_for_update()
            )).scalar_one_or_none()
            if daily_cash:
                column = {
                    'easypaisa zohaib': 'easypaisa_zohaib_sales',
                    'easypaisa yasir': 'easypaisa_yasir_sales',
                    'faysal bank': 'bank_sales',
                }.get((invoice.payment_method or 'cash').lower(), 'cash_sales')
                current = Decimal(str(getattr(daily_cash, column) or 0))
                if current < amount or Decimal(str(daily_cash.total_sales or 0)) < amount:
                    logging.warning(f"Delete {invoice.invoice_no}: daily cash {pay_date} {column} {current} < {amount}, set to 0")
                setattr(daily_cash, column, max(Decimal("0"), current - amount))
                daily_cash.total_sales = max(Decimal("0"), Decimal(str(daily_cash.total_sales or 0)) - amount)
                daily_cash.updated_at = date.today()
                db.add(daily_cash)

        # 4. Payment proofs of the bill; their screenshots are removed after commit
        proof_image_ids = await delete_invoice_proofs(db, invoice.id)

        await db.delete(invoice)
        await db.commit()
    except Exception as e:
        await db.rollback()
        logging.error(f"Error deleting walk-in invoice {invoice_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Invoice could not be deleted; nothing was changed"
        )

    if proof_image_ids is not None:
        await delete_proof_cloudinary(proof_image_ids)
        await publish_signals(PAYMENTS_REVIEW_SIGNAL, PAYMENTS_CASHIER_SIGNAL)

    return {
        "success": True,
        "message": "Invoice deleted: stock, stock entries and daily cash restored"
    }


@router.get("/walkin-invoices")
async def get_walkin_invoices(
    limit: int = Query(8, ge=1, le=200),
    skip: int = Query(0, ge=0),
    customer_id: str = Query(None),
    status: str = Query(None),
    date: str = Query(None),
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Get list of walk-in invoices with optional filtering
    Returns paginated data with total count for proper frontend pagination
    """
    # Build base statement with filters
    base_statement = select(Invoice)

    # Apply filters
    if customer_id:  # Search by invoice number OR customer name
        from sqlalchemy import or_
        base_statement = base_statement.where(
            or_(
                Invoice.invoice_no.ilike(f"%{customer_id}%"),
                Invoice.customer_name.ilike(f"%{customer_id}%")
            )
        )

    if status:
        try:
            status_enum = InvoiceStatus(status.lower())
            base_statement = base_statement.where(Invoice.status == status_enum)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid status value"
            )

    if date:
        try:
            target_date = datetime.strptime(date, "%Y-%m-%d").date()
            # Use payment_date for accurate filtering (matches what user selects)
            base_statement = base_statement.where(func.date(Invoice.payment_date) == target_date)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid date format. Use YYYY-MM-DD."
            )

    # Get total count (efficient using count query)
    count_statement = select(Invoice.id)
    if customer_id:
        from sqlalchemy import or_
        count_statement = count_statement.where(
            or_(
                Invoice.invoice_no.ilike(f"%{customer_id}%"),
                Invoice.customer_name.ilike(f"%{customer_id}%")
            )
        )

    if status:
        try:
            status_enum = InvoiceStatus(status.lower())
            count_statement = count_statement.where(Invoice.status == status_enum)
        except ValueError:
            pass  # Already validated above

    if date:
        try:
            target_date = datetime.strptime(date, "%Y-%m-%d").date()
            count_statement = count_statement.where(func.date(Invoice.payment_date) == target_date)
        except ValueError:
            pass  # Already validated above

    total_count = len((await db.execute(count_statement)).scalars().all())

    # Apply pagination and ordering
    statement = base_statement.offset(skip).limit(limit).order_by(Invoice.created_at.desc(), Invoice.id)

    result = await db.execute(statement)
    invoices = result.scalars().all()

    invoice_list = []
    for inv in invoices:
        try:
            items_data = json.loads(inv.items)
        except:
            items_data = []

        # Calculate total quantity from items
        total_quantity = 0
        for item in items_data:
            quantity = item.get('quantity', 0)
            total_quantity += int(quantity) if quantity else 0

        # Walk-in invoices are always paid in full immediately (payment_status is
        # hardcoded "paid" at creation, balance_due is always 0.0) — so
        # total_amount - amount_paid is never an outstanding balance, it's the
        # discount that was given (total_amount is pre-discount, amount_paid is
        # post-discount). Report it as such instead of a misleading "balance".
        discount = float(inv.discounts) if inv.discounts else 0.0

        invoice_list.append({
            "invoice_id": str(inv.id),
            "invoice_no": inv.invoice_no,
            # NOTE: No customer_id for walk-in invoices since they are from walk-in customers without accounts
            "customer_name": getattr(inv, 'customer_name', 'Walk-in Customer'),  # Name of walk-in customer
            "team_name": getattr(inv, 'team_name', ''),  # Assuming team name if available
            "quantity": total_quantity,
            "total_amount": float(inv.total_amount),
            "amount_paid": float(inv.amount_paid),
            "discount": discount,
            "date": (inv.payment_date or inv.created_at).strftime("%Y-%m-%d"),
            "status": getattr(inv, 'payment_status', 'paid'),  # Use payment_status instead of status
            "items": items_data,
            "created_at": inv.created_at.isoformat(),
            "updated_at": inv.updated_at.isoformat()
        })

    # Calculate total pages (ceiling division)
    total_pages = (total_count + limit - 1) // limit if limit > 0 else 0
    current_page = (skip // limit) + 1 if limit > 0 else 1

    # Return response with pagination metadata (same format as customer order API)
    return {
        "data": invoice_list,
        "total": total_count,
        "page": current_page,
        "limit": limit,
        "total_pages": total_pages,
        "has_more": current_page < total_pages
    }


@router.get("/walkin-invoices/{invoice_id}/receipt")
async def get_walkin_invoice_receipt(
    invoice_id: str,
    bill_type: str = Query("DUPLICATE BILL"),  # Callers fetching the receipt right after creation pass "SALE RECEIPT"
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Get invoice/receipt PDF for an existing walk-in invoice. Used both for the
    "duplicate bill" lookup feature and for fetching the receipt right after
    creation (create no longer returns the PDF inline — see create_walkin_invoice).
    """
    try:
        invoice_uuid = uuid.UUID(invoice_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid invoice ID format"
        )

    statement = select(Invoice).where(Invoice.id == invoice_uuid)
    result = await db.execute(statement)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found"
        )

    # Parse JSON fields for the PDF report
    try:
        items_data = json.loads(invoice.items)
    except:
        items_data = []

    try:
        totals_data = json.loads(invoice.totals)
    except:
        totals_data = {}

    # Generate PDF receipt using WeasyPrint
    pdf_data = generate_walkin_receipt_pdf(
        invoice_no=invoice.invoice_no,
        customer_name=invoice.customer_name,
        team_name="",
        items=items_data,
        total_amount=float(invoice.total_amount),
        total_discount=float(invoice.discounts or 0),
        amount_paid=float(invoice.amount_paid),
        balance_due=0.0,
        payment_method=invoice.payment_method,
        payment_status=invoice.payment_status,
        created_at=invoice.payment_date or invoice.created_at,
        bill_type=bill_type
    )

    # Return PDF as JSON (same as customer_invoice.py)
    return {"pdf": pdf_data}


@router.get("/walkin-invoices/by-idempotency-key/{idempotency_key}")
async def get_walkin_invoice_by_idempotency_key(
    idempotency_key: str,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),
    db: AsyncSession = Depends(get_db)
):
    """
    Look up whether a create attempt with this idempotency_key already succeeded.
    Used by the frontend on page load to resolve a "pending" key left over from a
    previous attempt whose response never arrived (e.g. lost connection / refresh),
    without guessing from cart content — the client always asks the server for the
    authoritative outcome before starting a new checkout attempt.
    """
    result = await db.execute(select(Invoice).where(Invoice.idempotency_key == idempotency_key))
    invoice = result.scalar_one_or_none()
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No invoice found for this key")
    return {"invoice_id": str(invoice.id), "invoice_no": invoice.invoice_no}


@router.get("/date/{date_str}")
async def get_walkin_invoices_by_date(
    date_str: str,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Get all walk-in invoices for a specific date
    """
    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid date format. Use YYYY-MM-DD."
        )

    # Query invoices on the specific date
    # Use payment_date for accurate filtering (matches what user selects)
    statement = select(Invoice).where(
        func.date(Invoice.payment_date) == target_date
    )

    result = await db.execute(statement)
    invoices = result.scalars().all()

    # Calculate total amounts for all invoices on that date
    total_amount = 0.0
    cash_amount = 0.0
    invoice_list = []

    for invoice in invoices:
        try:
            # Parse totals JSON to get the actual total
            totals_data = json.loads(invoice.totals)
            invoice_total = totals_data.get('total', 0.0)
            total_amount += float(invoice_total)
            
            # Track cash sales separately (case-insensitive)
            payment_method = (invoice.payment_method or '').lower().strip()
            if payment_method == 'cash':
                cash_amount += float(invoice_total)

            # Parse items JSON to get product details
            items_data = []
            try:
                items_data = json.loads(invoice.items)
            except (json.JSONDecodeError, TypeError):
                items_data = []

            # Create product details in the requested format
            products_list = []
            for item in items_data:
                product_detail = {
                    "Orderid": str(invoice.id),
                    "Product": str(item.get('product_name', item.get('pro_name', ''))),
                    "Price": float(item.get('unit_price', 0.0)),
                    "Amount Paid": float(item.get('total_price', 0.0)),
                    "Quantity": int(item.get('quantity', item.get('pro_quantity', 0))),
                    "Discount": float(item.get('discount', 0.0)),
                    "Total Discount": float(totals_data.get('discount', 0.0)) if isinstance(totals_data, dict) else 0.0,
                    "Cost": float(item.get('unit_price', 0.0)) * int(item.get('quantity', item.get('pro_quantity', 1))),
                    "Time": (invoice.payment_date or invoice.created_at).strftime("%H:%M:%S") if (invoice.payment_date or invoice.created_at) else "",
                    "Date": (invoice.payment_date or invoice.created_at).strftime("%Y-%m-%d") if (invoice.payment_date or invoice.created_at) else ""
                }
                products_list.append(product_detail)

            # Add invoice details to list
            invoice_list.append({
                "invoice_id": str(invoice.id),
                "invoice_no": str(invoice.invoice_no),
                "customer_name": invoice.customer_name,
                "total_amount": float(invoice_total),
                "payment_method": invoice.payment_method,
                "created_at": invoice.created_at.isoformat() if invoice.created_at else None,
                "products": products_list
            })
        except (ValueError, TypeError) as e:
            continue

    return {
        "date": date_str,
        "total_invoices": len(invoice_list),
        "total_amount": total_amount,
        "cash_amount": cash_amount,
        "invoices": invoice_list
    }


@router.get("/products-for-sales")
async def get_products_for_sales(
    search_term: str = Query(None),
    barcode: str = Query(None),
    limit: int = Query(50, ge=1, le=100),
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Get products for salesman to select from during sales
    Allows filtering by name, barcode, etc.
    """
    # Only include products with stock available
    scope = [Product.stock_level > 0]
    barcode = await search_term_for(db, barcode)  # a scanned batch barcode finds its product
    if barcode:
        scope.append(Product.barcode == barcode)
    statement = select(Product).where(*scope)

    # Apply search filters (any word order; spelling fallback)
    search_term = await search_term_for(db, search_term)  # a scanned batch barcode finds its product
    search = await product_search(db, search_term, Product.name, code_cols=[Product.barcode, Product.sku], scope=scope)
    if search:
        statement = statement.where(search.condition)

    # Apply limit and ordering
    order = search.order(Product.name.asc()) if search else (Product.name.asc(),)
    statement = statement.limit(limit).order_by(*order)

    result = await db.execute(statement)
    products = result.scalars().all()

    product_list = []
    for product in products:
        product_list.append({
            "id": str(product.id),
            "sku": product.sku,
            "name": product.name,
            "desc": product.desc,
            "unit_price": float(product.unit_price),
            "cost_price": float(product.cost_price),
            "tax_rate": float(product.tax_rate) if product.tax_rate else 0.0,
            "stock_level": product.stock_level,
            "barcode": product.barcode,
            "discount": float(product.discount) if product.discount else 0.0,
            "category": product.category,
            "attributes": product.attributes
        })

    return product_list


@router.get("/invoices-by-order-id/{order_id}")
async def get_invoice_by_order_id(
    order_id: str,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Get specific invoice by order ID (invoice ID)
    """
    try:
        invoice_uuid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order ID format"
        )

    statement = select(Invoice).where(Invoice.id == invoice_uuid)
    result = await db.execute(statement)
    invoice = result.scalar_one_or_none()

    if not invoice:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found"
        )

    # Parse JSON fields for response
    try:
        items_data = json.loads(invoice.items)
    except:
        items_data = []

    try:
        totals_data = json.loads(invoice.totals)
    except:
        totals_data = {}

    return {
        "invoice_id": str(invoice.id),
        "invoice_no": invoice.invoice_no,
        # NOTE: No customer_id for walk-in invoices since they are from walk-in customers without accounts
        "customer_name": invoice.customer_name,  # Name of walk-in customer
        # NOTE: No salesman_id for walk-in invoices since they are direct sales
        "items": items_data,
        "totals": totals_data,
        "total_amount": float(invoice.total_amount),
        "amount_paid": float(invoice.amount_paid),
        "balance_due": float(invoice.balance_due),
        "payment_status": invoice.payment_status,  # Will be "paid" for immediate payment
        "taxes": float(invoice.taxes),
        "discounts": float(invoice.discounts) if invoice.discounts else 0.0,
        "status": invoice.status.value if hasattr(invoice.status, 'value') else invoice.status,
        "payment_method": invoice.payment_method,  # Shows payment method (cash, card, etc.)
        "notes": invoice.notes or "",
        "created_by": str(invoice.created_by),
        "created_at": invoice.created_at.isoformat(),
        "updated_at": invoice.updated_at.isoformat()
        # NOTE: Removed payments_history for simplicity in walk-in invoices
    }


@router.get("/daily-invoice-report/{date_str}")
async def get_daily_invoice_report(
    date_str: str,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Get daily invoice report showing all invoices and totals for a specific date
    """
    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid date format. Use YYYY-MM-DD."
        )

    # Query invoices on the specific date
    # Use payment_date for accurate filtering (matches what user selects)
    statement = select(Invoice).where(
        func.date(Invoice.payment_date) == target_date
    )

    result = await db.execute(statement)
    invoices = result.scalars().all()

    # Calculate total amounts for all invoices on that date
    total_amount = 0.0
    total_paid = 0.0
    total_discount = 0.0
    invoice_list = []

    for invoice in invoices:
        try:
            # Parse totals JSON to get the actual total
            totals_data = json.loads(invoice.totals)
            invoice_total = totals_data.get('total', 0.0)
            total_amount += float(invoice_total)
            
            # Get amount paid
            total_paid += float(invoice.amount_paid)
            
            # Get discount
            total_discount += totals_data.get('discount', 0.0)

            # Parse items JSON to get product details
            items_data = []
            try:
                items_data = json.loads(invoice.items)
            except (json.JSONDecodeError, TypeError):
                items_data = []

            # Create product details in the requested format
            products_list = []
            for item in items_data:
                product_detail = {
                    "Orderid": str(invoice.id),
                    "Product": str(item.get('product_name', item.get('pro_name', ''))),
                    "Price": float(item.get('unit_price', 0.0)),
                    "Amount Paid": float(item.get('total_price', 0.0)),
                    "Quantity": int(item.get('quantity', item.get('pro_quantity', 0))),
                    "Discount": float(item.get('discount', 0.0)),
                    "Total Discount": float(totals_data.get('discount', 0.0)) if isinstance(totals_data, dict) else 0.0,
                    "Cost": float(item.get('unit_price', 0.0)) * int(item.get('quantity', item.get('pro_quantity', 1))),  # Calculate cost as price * quantity
                    "Time": (invoice.payment_date or invoice.created_at).strftime("%H:%M:%S") if (invoice.payment_date or invoice.created_at) else "",
                    "Date": (invoice.payment_date or invoice.created_at).strftime("%Y-%m-%d") if (invoice.payment_date or invoice.created_at) else ""
                }
                products_list.append(product_detail)

            # Add invoice details to list
            invoice_list.append({
                "invoice_id": str(invoice.id),
                "invoice_no": str(invoice.invoice_no),
                "customer_id": str(invoice.customer_id) if invoice.customer_id else None,
                # NOTE: No salesman_id for walk-in invoices since they are direct sales
                "total_amount": float(invoice_total),
                "amount_paid": float(invoice.amount_paid),
                "payment_method": invoice.payment_method,
                "payment_status": invoice.payment_status,
                "created_at": invoice.created_at.isoformat() if invoice.created_at else None,
                "products": products_list
            })
        except (ValueError, TypeError):
            # If parsing fails for this invoice, skip its amount in total
            continue

    return {
        "date": date_str,
        "total_invoices": len(invoice_list),
        "total_amount": total_amount,
        "total_paid": total_paid,
        "total_discount": total_discount,
        "invoices": invoice_list
    }


@router.post("/opening")
async def save_opening_balance(
    request_data: dict,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Save opening balance for the day (cash only)
    """
    date_str = request_data.get('date')
    amount = float(request_data.get('amount', 0))
    notes = request_data.get('notes', '')
    
    if not date_str:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Date is required")
    
    try:
        date_obj = date.fromisoformat(date_str)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format")
    
    existing = await db.execute(select(DailyCash).where(DailyCash.date == date_obj))
    daily_cash = existing.scalar_one_or_none()
    
    if daily_cash:
        daily_cash.cash_opening = Decimal(str(amount))
        daily_cash.total_opening = Decimal(str(amount))  # Total opening = cash opening
        daily_cash.opening_notes = notes
        daily_cash.updated_at = date.today()
    else:
        daily_cash = DailyCash(
            date=date_obj,
            cash_opening=Decimal(str(amount)),
            total_opening=Decimal(str(amount)),  # Total opening = cash opening
            opening_notes=notes,
            created_at=date.today(),
            updated_at=date.today()
        )
        db.add(daily_cash)
    
    await db.commit()
    await db.refresh(daily_cash)
    
    return {
        "message": "Opening balance saved successfully",
        "date": date_str,
        "amount": amount
    }


@router.post("/closing")
async def save_closing_balance(
    request_data: dict,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Save closing balance for the day (total of all payment methods)
    Expected = total_opening + total_sales
    """
    date_str = request_data.get('date')
    amount = float(request_data.get('amount', 0))
    notes = request_data.get('notes', '')

    if not date_str:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Date is required")

    try:
        date_obj = date.fromisoformat(date_str)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format")

    existing = await db.execute(select(DailyCash).where(DailyCash.date == date_obj))
    daily_cash = existing.scalar_one_or_none()

    if not daily_cash:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No opening balance found for this date. Please save opening first."
        )

    # Calculate expected and difference (total based)
    expected = float(daily_cash.total_opening) + float(daily_cash.total_sales)
    difference = amount - expected

    daily_cash.total_closing = Decimal(str(amount))
    daily_cash.total_expected = Decimal(str(expected))
    daily_cash.total_difference = Decimal(str(difference))
    daily_cash.closing_notes = notes
    daily_cash.updated_at = date.today()

    await db.commit()
    await db.refresh(daily_cash)

    return {
        "message": "Closing balance saved successfully",
        "date": date_str,
        "opening": float(daily_cash.total_opening),
        "sales": float(daily_cash.total_sales),
        "expected": expected,
        "closing": amount,
        "difference": difference,
        "balanced": difference == 0
    }


@router.get("/daily-cash/{date_str}")
async def get_daily_cash(
    date_str: str,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Get daily cash record for a specific date
    """
    try:
        date_obj = date.fromisoformat(date_str)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format")

    result = await db.execute(select(DailyCash).where(DailyCash.date == date_obj))
    daily_cash = result.scalar_one_or_none()

    if not daily_cash:
        return {
            "date": date_str,
            "found": False
        }

    return {
        "date": date_str,
        "found": True,
        "id": str(daily_cash.id),
        "cash_opening": float(daily_cash.cash_opening),
        "cash_sales": float(daily_cash.cash_sales),
        "easypaisa_zohaib_opening": float(daily_cash.easypaisa_zohaib_opening),
        "easypaisa_zohaib_sales": float(daily_cash.easypaisa_zohaib_sales),
        "easypaisa_yasir_opening": float(daily_cash.easypaisa_yasir_opening),
        "easypaisa_yasir_sales": float(daily_cash.easypaisa_yasir_sales),
        "bank_opening": float(daily_cash.bank_opening),
        "bank_sales": float(daily_cash.bank_sales),
        "total_opening": float(daily_cash.total_opening),
        "total_sales": float(daily_cash.total_sales),
        "total_expected": float(daily_cash.total_expected) if daily_cash.total_expected else None,
        "total_closing": float(daily_cash.total_closing) if daily_cash.total_closing else None,
        "total_difference": float(daily_cash.total_difference) if daily_cash.total_difference else None,
        "opening_notes": daily_cash.opening_notes,
        "closing_notes": daily_cash.closing_notes
    }


@router.get("/today")
async def get_today_sales_report(
    date_str: Optional[str] = None,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Get today's sales report with opening, sales, expenses, and cash in hand
    """
    from src.models.expense import Expense
    
    # Use provided date or today's date
    if date_str:
        try:
            target_date = date.fromisoformat(date_str)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format")
    else:
        target_date = date.today()

    # Get daily cash record
    daily_cash_result = await db.execute(select(DailyCash).where(DailyCash.date == target_date))
    daily_cash = daily_cash_result.scalar_one_or_none()

    # Get total expenses for the date: Daily only, Monthly ones (rent, salary...) aren't paid from the counter
    expense_conditions = [Expense.expense_date == target_date, Expense.is_monthly == False]

    expenses_result = await db.execute(
        select(func.sum(Expense.amount)).where(and_(*expense_conditions))
    )
    total_expenses = expenses_result.scalar_one_or_none() or Decimal('0.00')

    # Calculate values
    opening = float(daily_cash.total_opening) if daily_cash else 0.00
    total_sales = float(daily_cash.total_sales) if daily_cash else 0.00
    
    # Payment method breakdown
    cash_sales = float(daily_cash.cash_sales) if daily_cash else 0.00
    easypaisa_zohaib_sales = float(daily_cash.easypaisa_zohaib_sales) if daily_cash else 0.00
    easypaisa_yasir_sales = float(daily_cash.easypaisa_yasir_sales) if daily_cash else 0.00
    bank_sales = float(daily_cash.bank_sales) if daily_cash else 0.00
    
    # Calculate cash in hand: opening + cash sales - expenses
    # (EasyPaisa and Bank amounts are not in hand)
    cash_in_hand = float(daily_cash.cash_opening) if daily_cash else 0.00
    cash_in_hand += cash_sales
    cash_in_hand -= float(total_expenses)

    return {
        "date": target_date.isoformat(),
        "opening": opening,
        "total_sales": total_sales,
        "cash_sales": cash_sales,
        "easypaisa_zohaib_sales": easypaisa_zohaib_sales,
        "easypaisa_yasir_sales": easypaisa_yasir_sales,
        "bank_sales": bank_sales,
        "total_expenses": float(total_expenses),
        "cash_in_hand": cash_in_hand,
        "has_opening": daily_cash is not None and daily_cash.total_opening > 0
    }


def generate_walkin_receipt_pdf(invoice_no, customer_name, team_name, items, total_amount,
                                  total_discount, amount_paid, balance_due, payment_method,
                                  payment_status, created_at, bill_type: str = "SALE RECEIPT"):
    """Generate thermal receipt style PDF using weasyprint (same as customer_invoice.py)"""

    # Simplify payment method name (e.g., "EasyPaisa Sir Yasir" -> "EasyPaisa")
    display_payment_method = payment_method or "Cash"
    if "easypaisa" in display_payment_method.lower():
        display_payment_method = "EasyPaisa"
    elif "faysal" in display_payment_method.lower():
        display_payment_method = "Faysal Bank"
    elif "cash" in display_payment_method.lower():
        display_payment_method = "Cash"
    elif "credit" in display_payment_method.lower():
        display_payment_method = "Credit"

    # created_at is stored as naive local (Asia/Karachi) time already - no UTC shift needed
    created_at_pkt = created_at if created_at.tzinfo is None else created_at.astimezone(PKT)
    date_str = created_at_pkt.strftime("%m-%d-%Y %I:%M %p")

    # Build items rows (same as customer_invoice.py)
    items_rows = ""
    items_block_height = 0
    for item in items:
        name = str(item.get('product_name', ''))  # No truncation - show full name
        qty = int(item.get('quantity', 0))
        price = float(item.get('unit_price', 0))
        disc = float(item.get('discount', 0))
        total = float(item.get('total_price', 0))
        items_rows += f'<tr><td style="width: 40%; border-bottom: 1px dashed #000; padding: 2px;"><div style="font-weight: bold; margin-bottom: 3px;">{name}</div></td><td style="width: 15%; border-bottom: 1px dashed #000; padding: 2px; text-align: center;">{price:.0f}</td><td style="width: 12%; border-bottom: 1px dashed #000; padding: 2px; text-align: center;">{qty}</td><td style="width: 13%; border-bottom: 1px dashed #000; padding: 2px; text-align: center;">{disc:.0f}</td><td style="width: 20%; border-bottom: 1px dashed #000; padding: 2px; text-align: center;">{total:.0f}</td></tr>\n'
        # Name column is only ~40% of the 246px receipt width and unrestricted
        # in length, so long names wrap onto multiple lines - account for that
        # when sizing the page, or long-name rows would overflow onto a 2nd page
        wrapped_lines = max(1, -(-max(len(name), 1) // 14))
        items_block_height += 28 + max(0, wrapped_lines - 1) * 15

    # Page height must grow with item count (and wrapped name lines),
    # otherwise rows get pushed past the fixed-size @page box.
    # 570 = measured CSS box height of everything except the item rows
    # (header/logo + info + duplicate label + table head/margins + totals +
    # payment + footer) + 10% buffer.
    page_height = 570 + items_block_height

    current_date = created_at_pkt.strftime('%d-%m-%Y %I:%M %p')
    team_line = f" | <strong>Team:</strong> {team_name}" if team_name else ""

    # Logo - use European Sports logo from backend Images folder
    import os
    logo_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        'Images',
        'european-logo-blk.svg'
    )

    logo_html = '🏆'  # Default fallback
    try:
        if os.path.exists(logo_path):
            with open(logo_path, 'r', encoding='utf-8') as f:
                svg_content = f.read()
                # Embed SVG directly in HTML
                logo_html = f'<div style="text-align:center;margin:5px 0;">{svg_content}</div>'
        else:
            # Try without Images folder (root src folder)
            alt_logo_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                'european-logo-blk.svg'
            )
            if os.path.exists(alt_logo_path):
                with open(alt_logo_path, 'r', encoding='utf-8') as f:
                    svg_content = f.read()
                    logo_html = f'<div style="text-align:center;margin:5px 0;">{svg_content}</div>'
    except Exception as e:
        logo_html = '🏆'

    # Shop contact/address from the branch config (empty -> line omitted)
    shop = this_branch()
    contact_html = "".join(
        f'<p class="contact">{line}</p>'
        for line in ([f"Contact: {shop.contact}"] if shop.contact else []) + ([shop.address] if shop.address else [])
    )

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <style>
            @page {{
                size: 246px {page_height}px;
                margin: 0;
            }}
            body {{
                width: 246px;
                font-family: Arial, Helvetica, sans-serif;
                font-size: 10px;
                margin: 0;
                padding: 0 5px;
                box-sizing: border-box;
                line-height: 1.5;
            }}
            .header {{
                text-align: center;
                margin-bottom: 10px;
                border-bottom: 2px solid #000;
                padding-bottom: 10px;
                padding-top: 5px;
            }}
            .header h1 {{
                font-size: 14px;
                margin: 2px 0;
                font-weight: bold;
                text-transform: uppercase;
                letter-spacing: 1px;
            }}
            .logo {{
                margin: 0 0 8px 0;
                text-align: center;
            }}
            .logo svg {{
                max-width: 140px;
                max-height: 140px;
                width: auto;
                height: auto;
                display: block;
                margin: 0 auto;
            }}
            .contact {{
                font-size: 10px;
                margin: 3px 0;
                text-align: center;
            }}
            .info {{
                font-size: 9px;
                margin: 8px 0;
                border-bottom: 2px solid #000;
                padding-bottom: 8px;
                padding-top: 5px;
            }}
            .info p {{
                margin: 3px 0;
                font-weight: normal;
            }}
            .info strong {{
                font-weight: 600;
            }}
            .duplicate {{
                text-align: center;
                font-size: 12px;
                font-weight: bold;
                margin: 8px 0;
                border-bottom: 2px solid #000;
                padding-bottom: 6px;
                padding-top: 3px;
                letter-spacing: 1px;
            }}
            table {{
                width: 100%;
                border-collapse: collapse;
                font-size: 9px;
                margin: 8px 0;
            }}
            th {{
                border-top: 2px solid #000;
                border-bottom: 2px solid #000;
                font-size: 9px;
                font-weight: 600;
                padding: 5px 2px;
                text-align: left;
                font-weight: 500;
            }}
            td {{
                font-size: 9px;
                padding: 5px 2px;
                vertical-align: top;
                text-align: center;
                border-bottom: 1px dashed #000;
            }}
            td:first-child {{
                text-align: left;
            }}
            .item-name {{
                font-weight: bold;
                display: block;
                width: 100%;
            }}
            .totals {{
                border-top: 2px solid #000;
                margin-top: 10px;
                padding-top: 8px;
                padding-bottom: 5px;
            }}
            .total-row {{
                font-weight: bold;
                font-size: 10px;
                margin: 3px 0;
            }}
            .total-label {{
                display: inline-block;
                min-width: 160px;
                font-weight: bold;
            }}
            .total-value {{
                font-weight: bold;
                text-align: right;
            }}
            .payment {{
                border-top: 2px solid #000;
                margin-top: 8px;
                padding-top: 2px;
                padding-bottom: 0px;
                text-align: center;
                font-size: 9px;
                font-weight: bold;
            }}
            .footer {{
                border-top: 2px solid #000;
                margin-top: 8px;
                padding-top: 8px;
                padding-bottom: 8px;
                text-align: center;
                font-size: 7px;
            }}
            .footer p {{
                margin: 4px 0;
                font-weight: bold;
            }}
        </style>
    </head>
    <body>
        <div class="header">
            <div class="logo">
                {logo_html}
            </div>
            {contact_html}
        </div>
        <div class="info">
            <p><strong>Date:</strong> {current_date}</p>
            <p><strong>Bill No:</strong> {invoice_no}</p>
            <p><strong>Name:</strong> {customer_name}{team_line}</p>
            <p><strong>Ph:</strong> 00 | <strong>Remarks:</strong> 0</p>
        </div>
        <div class="duplicate">{bill_type}</div>
        <table>
            <thead>
                <tr>
                    <th style="width: 35%;">Item</th>
                    <th style="width: 15%;" class="text-right">Price</th>
                    <th style="width: 12%;" class="text-center">Qty</th>
                    <th style="width: 13%;" class="text-right">Disc</th>
                    <th style="width: 25%;" class="text-right">Amount</th>
                </tr>
            </thead>
            <tbody>
                {items_rows}
            </tbody>
        </table>
        <div class="totals">
            <p class="total-row"><span class="total-label">Sub Total:</span><span class="total-value">{total_amount:.0f}</span></p>
            <p class="total-row"><span class="total-label">Total Discount(Rs):</span><span class="total-value">{total_discount:.0f}</span></p>
            <p class="total-row"><span class="total-label">Total Bill:</span><span class="total-value">{total_amount - total_discount:.0f}</span></p>
            <p class="total-row"><span class="total-label">Amount Paid:</span><span class="total-value">{amount_paid:.0f}</span></p>
            <p class="total-row"><span class="total-label">Balance:</span><span class="total-value">{(total_amount - total_discount) - amount_paid:.0f}</span></p>
        </div>
        <div class="payment">
            <p>Payment Mode: {display_payment_method}</p>
        </div>
        <div class="footer">
            <p>Thankyou For Shopping. Come Again.</p>
            <p>No Returns. Exchange is accepted within 2 days only with the original purchase receipt (bill).</p>
        </div>
    </body>
    </html>
    """

    # Generate PDF using weasyprint
    try:
        from weasyprint import HTML, CSS

        # Create HTML document
        html_doc = HTML(string=html_content)

        # Write PDF with custom page size (57mm = 216 CSS pixels at 96 DPI)
        pdf_bytes = html_doc.write_pdf()
        encoded_pdf = base64.b64encode(pdf_bytes).decode()
    except Exception as e:
        # Fallback - narrow page (57mm approx = 216px width, height auto)
        encoded_pdf = base64.b64encode(b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 216 400] >>\nendobj\nxref\n0 4\ntrailer\n<< /Size 4 /Root 1 0 R >>\n%%EOF").decode()

    return encoded_pdf  # Return string, NOT Response