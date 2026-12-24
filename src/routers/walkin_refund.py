from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Dict, Optional
import uuid
import json
import base64
from datetime import datetime, date
from decimal import Decimal
from sqlalchemy import select, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
import logging

from ..database.database import get_db
from ..models.refund import Refund, RefundRead, RefundCreate, RefundUpdate
from ..models.invoice import Invoice
from ..models.product import Product
from ..models.customer import Customer
from ..models.user import User
from ..models.daily_cash import DailyCash
from ..models.batch import ProductBatch
from ..auth.session_auth import get_current_user_from_session, admin_required_from_session, cashier_required_from_session, employee_required_from_session, admin_cashier_employee_required_from_session
from .walkin_invoice import pkt_now

router = APIRouter()


def _line_key(item: dict) -> tuple:
    """A bill line: the product + its batch (one product can be sold from two batches on
    one bill, each its own line). Old bills / items without a batch: the name alone."""
    return (item.get('product_name'), item.get('product_batch_id') or None)


async def _return_stock(db: AsyncSession, item: dict, qty: int) -> None:
    """Put qty of a bill line back on the shelf (negative qty takes it off again, when a
    refund is deleted): the product's shop stock, and its batch line's when it was sold
    from a batch - so the piece sells again at that batch's price."""
    product = None
    if item.get('product_id'):
        try:
            product = await db.get(Product, uuid.UUID(str(item['product_id'])))
        except ValueError:
            product = None
    if product is None:
        product = (await db.execute(select(Product).where(Product.name == item.get('product_name')))).scalar_one_or_none()
    if product:
        product.stock_level = max((product.stock_level or 0) + qty, 0)
        db.add(product)
    if item.get('product_batch_id'):
        product_batch = await db.get(ProductBatch, uuid.UUID(str(item['product_batch_id'])))
        if product_batch:
            product_batch.stock_level = max((product_batch.stock_level or 0) + qty, 0)
            db.add(product_batch)


async def _open_daily_cash(db: AsyncSession, day: date) -> DailyCash:
    """The day's cash record, locked. A refund before the day's first bill / opening balance
    opens it at zero, so the refund is never left out of that day's cash."""
    zero = Decimal('0')
    await db.execute(
        pg_insert(DailyCash).values(
            id=uuid.uuid4(), date=day,
            cash_opening=zero, cash_sales=zero,
            easypaisa_zohaib_opening=zero, easypaisa_zohaib_sales=zero,
            easypaisa_yasir_opening=zero, easypaisa_yasir_sales=zero,
            bank_opening=zero, bank_sales=zero,
            total_opening=zero, total_sales=zero,
            created_at=date.today(), updated_at=date.today(),
        ).on_conflict_do_nothing(index_elements=['date'])
    )
    return (await db.execute(
        select(DailyCash).where(DailyCash.date == day).with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one()


def _add_to_daily_cash(daily_cash: DailyCash, payment_method: Optional[str], amount: Decimal) -> None:
    """Add amount to the day's column of the bill's payment method and its total
    (a refund is a negative amount; giving it back is a positive one)."""
    column = {
        'easypaisa zohaib': 'easypaisa_zohaib_sales',
        'easypaisa yasir': 'easypaisa_yasir_sales',
        'faysal bank': 'bank_sales',
    }.get((payment_method or 'cash').lower().strip(), 'cash_sales')
    setattr(daily_cash, column, getattr(daily_cash, column) + amount)
    daily_cash.total_sales = daily_cash.total_sales + amount
    daily_cash.updated_at = date.today()


@router.post("/refunds/walkin-invoice")
async def create_walkin_invoice_refund(
    request_data: dict,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Create a refund for a walk-in invoice
    When a refund is processed, the refunded products are added back to inventory
    """
    # Extract data from request body
    invoice_id = request_data.get('invoice_id')
    refunded_items = request_data.get('refunded_items', [])
    refund_amount = request_data.get('amount', 0.0)
    refund_reason = request_data.get('reason', '')
    customer_id = request_data.get('customer_id')  # Optional
    refund_created_at_raw = request_data.get('created_at')  # Optional: from the Refund Date picker

    # Validate required fields
    if not invoice_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invoice ID is required"
        )

    if not refunded_items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Refunded items are required"
        )

    refund_created_at = None
    if refund_created_at_raw:
        try:
            refund_created_at = datetime.fromisoformat(str(refund_created_at_raw).replace('Z', '+00:00'))
            if refund_created_at.tzinfo is not None:
                refund_created_at = refund_created_at.replace(tzinfo=None)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid refund date format"
            )

    # Validate invoice exists
    try:
        invoice_uuid = uuid.UUID(invoice_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid invoice ID format"
        )

    invoice_result = await db.execute(select(Invoice).where(Invoice.id == invoice_uuid))
    invoice = invoice_result.scalar_one_or_none()
    if not invoice:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found"
        )

    # Get invoice number for storing in refund record
    invoice_number = invoice.invoice_no

    # Validate customer exists if provided
    customer_id_uuid = None
    if customer_id:
        try:
            customer_id_uuid = uuid.UUID(customer_id)
            customer_result = await db.execute(select(Customer).where(Customer.id == customer_id_uuid))
            customer = customer_result.scalar_one_or_none()
            if not customer:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Customer not found"
                )
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid customer ID format"
            )

    # NOTE: the actual refund amount validation happens further below. We don't try
    # to auto-apply/prorate discounts here — a discount applied at the end of a
    # multi-product bill isn't reliably attributable to one product, so the cashier
    # enters the real refund amount themselves. The server just sanity-caps it at
    # the item's listed (undiscounted) price for the requested quantity, using the
    # invoice's own stored unit_price — never the client-submitted one.

    # Check if invoice is already fully refunded
    if invoice.payment_status == 'refunded':
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This invoice has already been fully refunded."
        )

    # Parse original invoice items to validate refund items
    original_items = []
    try:
        original_items = json.loads(invoice.items)
    except (json.JSONDecodeError, TypeError):
        original_items = []

    # Get all previous refunds for this invoice to calculate already refunded quantities
    from ..models.refund import Refund
    
    refunds_statement = select(Refund).where(Refund.invoice_id == invoice_uuid).order_by(Refund.created_at.desc())
    refunds_result = await db.execute(refunds_statement)
    previous_refunds = refunds_result.scalars().all()
    
    # Calculate already refunded quantities per bill line (product + batch)
    already_refunded_qty = {}
    for refund in previous_refunds:
        try:
            refund_items = json.loads(refund.items)
            for item in refund_items:
                key = _line_key(item)
                already_refunded_qty[key] = already_refunded_qty.get(key, 0) + item.get('quantity_returned', 0)
        except:
            pass
    
    # Validate each refunded item
    computed_max_refund_total = Decimal('0')
    for refund_item in refunded_items:
        product_name = refund_item.get('product_name')
        quantity_returned = int(refund_item.get('quantity_returned', 0))

        if quantity_returned <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Quantity for product '{product_name}' must be positive"
            )

        # Find the line in the original invoice: by product + batch when the client sends
        # the batch, else the product's first line (bills from before batches)
        original_item = None
        for item in original_items:
            if item.get('product_name') != product_name:
                continue
            if refund_item.get('product_batch_id') and item.get('product_batch_id') != refund_item.get('product_batch_id'):
                continue
            original_item = item
            break

        if not original_item:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Product '{product_name}' not found in original invoice"
            )

        # Check original quantity
        original_qty = int(original_item.get('quantity', 0))
        
        # The refund line carries the bill line's batch / product (record + delete use them)
        refund_item['product_batch_id'] = original_item.get('product_batch_id')
        if original_item.get('batch_barcode'):
            refund_item['batch_barcode'] = original_item.get('batch_barcode')
        if original_item.get('product_id'):
            refund_item['product_id'] = original_item.get('product_id')

        # Check if already refunded
        already_refunded = already_refunded_qty.get(_line_key(original_item), 0)
        remaining_qty = original_qty - already_refunded
        
        if remaining_qty <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Already refunded! Product '{product_name}' was fully refunded. Original qty: {original_qty}, Already refunded: {already_refunded}"
            )
        
        if quantity_returned > remaining_qty:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot refund {quantity_returned} of '{product_name}'. Only {remaining_qty} remaining (Original: {original_qty}, Already refunded: {already_refunded})"
            )

        # Sanity ceiling for this line — the item's own listed unit_price (from the
        # invoice, not the client), never discount-adjusted. The cashier decides
        # the actual refund amount; this just blocks refunding more than the item
        # was ever sold for.
        item_unit_price = float(original_item.get('unit_price', 0))
        computed_max_refund_total += Decimal(str(item_unit_price * quantity_returned))

        # Back on the shelf: the product's shop stock, and its batch's when sold from one
        await _return_stock(db, original_item, quantity_returned)
        await db.commit()

    # Sanity check only — cashier-entered amount must not exceed the items' listed
    # (undiscounted) price for the requested quantity. Small epsilon for rounding.
    if Decimal(str(refund_amount)) > computed_max_refund_total + Decimal("0.01"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Refund amount ({refund_amount}) exceeds the listed price of the refunded items ({computed_max_refund_total:.2f})."
        )

    # Create refund object
    refund_obj = Refund(
        invoice_id=invoice_uuid,
        invoice_no=invoice_number,  # Store invoice number directly
        items=json.dumps(refunded_items),
        amount=Decimal(str(refund_amount)),
        reason=refund_reason,
        processed_by=current_user.id,
        **({"created_at": refund_created_at} if refund_created_at else {})
    )

    # Add to database
    db.add(refund_obj)
    await db.commit()
    await db.refresh(refund_obj)

    # Update the original invoice's payment status.
    # Note: we don't reduce amount_paid — it represents the original payment.
    # Refunds are netted out separately at the reporting layer (see sales_view.py,
    # which sums Refund.amount), so amount_paid must stay as the historical figure.
    #
    # Mark 'refunded' only once every item on the invoice has been fully returned
    # (across this and any previous refunds); otherwise 'partial'.
    all_refunded_qty = dict(already_refunded_qty)
    for ri in refunded_items:
        key = _line_key(ri)
        all_refunded_qty[key] = all_refunded_qty.get(key, 0) + int(ri.get('quantity_returned', 0))

    fully_refunded = bool(original_items) and all(
        all_refunded_qty.get(_line_key(item), 0) >= int(item.get('quantity', 0))
        for item in original_items
    )

    invoice.payment_status = 'refunded' if fully_refunded else 'partial'
    invoice.updated_at = datetime.now()
    await db.commit()

    # Keep cash-in-hand accurate: reverse this sale's contribution to the
    # refunded date's daily_cash totals by the refunded amount, mirroring how
    # create_walkin_invoice adds to it (walkin_invoice.py), just subtracted.
    # Uses the picked Refund Date (if provided) so a backdated refund adjusts
    # that day's cash drawer, not today's.
    refund_date_obj = refund_created_at.date() if refund_created_at else pkt_now().date()
    daily_cash = await _open_daily_cash(db, refund_date_obj)
    _add_to_daily_cash(daily_cash, invoice.payment_method, -Decimal(str(refund_amount)))
    await db.commit()

    # Return success message instead of PDF
    return {
        "success": True,
        "message": "Refund processed successfully",
        "refund_id": str(refund_obj.id),
        "invoice_id": str(invoice_uuid),
        "refunded_amount": float(refund_amount)
    }


@router.get("/refunds/walkin-invoice")
async def get_walkin_invoice_refunds(
    limit: int = Query(10, ge=1, le=200),
    skip: int = Query(0, ge=0),
    customer_id: str = Query(None),
    invoice_id: str = Query(None),
    date: str = Query(None),
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Get list of walk-in invoice refunds with optional filtering
    Returns paginated data with total count for proper frontend pagination
    """
    # Build base statement with filters
    base_statement = select(Refund)

    # Apply filters
    if customer_id:
        try:
            customer_uuid = uuid.UUID(customer_id)
            base_statement = base_statement.where(Refund.customer_id == customer_uuid)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid customer ID format"
            )

    if invoice_id:
        try:
            invoice_uuid = uuid.UUID(invoice_id)
            base_statement = base_statement.where(Refund.invoice_id == invoice_uuid)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid invoice ID format"
            )

    if date:
        try:
            target_date = datetime.strptime(date, "%Y-%m-%d").date()
            base_statement = base_statement.where(func.date(Refund.created_at) == target_date)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid date format. Use YYYY-MM-DD."
            )

    # Get total count (efficient using count query)
    count_statement = select(Refund.id)
    if customer_id:
        try:
            customer_uuid = uuid.UUID(customer_id)
            count_statement = count_statement.where(Refund.customer_id == customer_uuid)
        except ValueError:
            pass  # Already validated above

    if invoice_id:
        try:
            invoice_uuid = uuid.UUID(invoice_id)
            count_statement = count_statement.where(Refund.invoice_id == invoice_uuid)
        except ValueError:
            pass  # Already validated above

    if date:
        try:
            target_date = datetime.strptime(date, "%Y-%m-%d").date()
            count_statement = count_statement.where(func.date(Refund.created_at) == target_date)
        except ValueError:
            pass  # Already validated above

    total_count = len((await db.execute(count_statement)).scalars().all())

    # Apply pagination and ordering
    statement = base_statement.offset(skip).limit(limit).order_by(Refund.created_at.desc(), Refund.id)

    result = await db.execute(statement)
    refunds = result.scalars().all()

    refund_list = []
    for rf in refunds:
        try:
            items_data = json.loads(rf.items)
        except:
            items_data = []

        refund_list.append({
            "refund_id": str(rf.id),
            "invoice_id": str(rf.invoice_id),
            "invoice_no": rf.invoice_no,  # Include invoice number
            "refunded_items": items_data,
            "refund_amount": float(rf.amount),
            "refund_reason": rf.reason,
            "processed_by": str(rf.processed_by),
            "created_at": rf.created_at.isoformat(),
            "updated_at": rf.updated_at.isoformat()
        })

    # Calculate total pages (ceiling division)
    total_pages = (total_count + limit - 1) // limit if total_count > 0 else 0

    # Return response with pagination metadata (same format as products API)
    return {
        "data": refund_list,
        "total": total_count,
        "page": (skip // limit) + 1 if limit > 0 else 1,
        "limit": limit,
        "total_pages": total_pages,
        "has_more": skip + len(refund_list) < total_count
    }


@router.put("/refunds/walkin-invoice/{refund_id}")
async def update_walkin_invoice_refund(
    refund_id: str,
    refund_update: RefundUpdate,
    current_user: User = Depends(admin_cashier_employee_required_from_session()),  # All authenticated users can access
    db: AsyncSession = Depends(get_db)
):
    """
    Update a specific walk-in invoice refund
    Allows updating refund details including date and amount
    The day's cash follows: the refund goes back into its old day and out of its new one
    """
    from uuid import UUID
    from sqlalchemy import select
    from ..models.refund import Refund
    
    try:
        refund_uuid = UUID(refund_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid refund ID format"
        )

    # Get the existing refund
    statement = select(Refund).where(Refund.id == refund_uuid).with_for_update()
    result = await db.execute(statement)
    refund = result.scalar_one_or_none()

    if not refund:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Refund not found"
        )

    old_day, old_amount = refund.created_at.date(), refund.amount

    # Update fields if provided
    update_data = refund_update.dict(exclude_unset=True)
    if update_data.get('created_at') and update_data['created_at'].tzinfo is not None:
        update_data['created_at'] = update_data['created_at'].replace(tzinfo=None)
    for field, value in update_data.items():
        if hasattr(refund, field):
            setattr(refund, field, value)

    # Daily cash: same rule as a new refund, saved together with the refund itself
    new_day = refund.created_at.date()
    if new_day != old_day or refund.amount != old_amount:
        rows = (await db.execute(
            select(DailyCash).where(DailyCash.date.in_([old_day, new_day])).order_by(DailyCash.date).with_for_update()
        )).scalars().all()
        days = {row.date: row for row in rows}
        if old_day in days and new_day not in days:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"No daily cash record for {new_day.strftime('%d/%m/%Y')}, so the refund cannot be moved to that date"
            )
        payment_method = (await db.execute(
            select(Invoice.payment_method).where(Invoice.id == refund.invoice_id)
        )).scalar_one_or_none()
        if old_day in days:
            _add_to_daily_cash(days[old_day], payment_method, old_amount)
        if new_day in days:
            _add_to_daily_cash(days[new_day], payment_method, -refund.amount)

    # Update the timestamp
    refund.updated_at = datetime.now()

    await db.commit()
    await db.refresh(refund)

    return {
        "success": True,
        "message": "Refund updated successfully",
        "refund_id": str(refund.id)
    }
