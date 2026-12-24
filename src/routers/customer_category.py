from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List, Optional
from uuid import UUID
import uuid

from ..database.database import get_db
from ..models.customer_category import (
    CustomerCategory,
    CustomerCategoryCreate,
    CustomerCategoryUpdate,
    CustomerCategoryRead,
    SubCategorySchema
)
from ..models.ideal_price import IdealPrice
from ..models.price_modifier import PriceModifier
from ..models.user import User
from ..auth.session_auth import employee_required_from_session, employee_order_booker_required_from_session

router = APIRouter(prefix="/customer-category", tags=["Customer Category"])


def _sub_category_dict(sc) -> dict:
    """One sub-category as stored in / returned from the JSONB column (dict or schema in).
    dye_options keeps only options that still exist in this sub-category."""
    if not isinstance(sc, dict):
        sc = sc.model_dump()
    options = sc.get("options") or []
    return {
        "sub_category": sc["sub_category"],
        "options": options,
        "is_modifier": sc.get("is_modifier", False),
        "is_optional": sc.get("is_optional", False),
        "dye_options": [o for o in (sc.get("dye_options") or []) if o in options],
    }


def _check_dye_rates(single, qty) -> None:
    for label, value in (("1-4 pcs", single), ("5-15 pcs", qty)):
        if value is not None and value < 1:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Dye rate for {label} must be 1 or more")


KIT_ROLES = ("jersey", "short", "trouser")


def _check_kit(role, flat):
    """Cleaned (kit_role, kit_flat_charge). Only Jersey / Short carry a kit flat."""
    role = (role or "").strip().lower() or None
    if role is not None and role not in KIT_ROLES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Kit must be Jersey, Short or Trouser")
    if flat is not None and flat < 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Kit flat cannot be negative")
    return role, (flat if role in ("jersey", "short") else None)


@router.post("/", response_model=CustomerCategoryRead)
async def create_customer_category(
    category: CustomerCategoryCreate,
    current_user: User = Depends(employee_required_from_session()),
    db: AsyncSession = Depends(get_db)
):
    """
    Add a new customer category with multiple sub-categories and options
    All sub-categories and options are saved in a single row as JSONB
    Requires employee role
    """
    # Check if category with same main_category already exists
    result = await db.execute(
        select(CustomerCategory).where(
            CustomerCategory.main_category == category.main_category
        )
    )
    existing = result.scalar_one_or_none()

    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A category with this name already exists"
        )

    # Convert sub_categories to list of dicts for JSONB storage (with proper key order)
    sub_categories_data = [_sub_category_dict(sc) for sc in category.sub_categories]
    _check_dye_rates(category.dye_rate_single, category.dye_rate_qty)

    if category.mockup_charge is not None and category.mockup_charge < 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Flat charges cannot be negative")
    kit_role, kit_flat_charge = _check_kit(category.kit_role, category.kit_flat_charge)

    db_category = CustomerCategory(
        main_category=category.main_category,
        sub_categories=sub_categories_data,
        branch=category.branch,
        mockup_charge=category.mockup_charge,
        dtf_enabled=category.dtf_enabled,
        dye_rate_single=category.dye_rate_single,
        dye_rate_qty=category.dye_rate_qty,
        kit_role=kit_role,
        kit_flat_charge=kit_flat_charge
    )

    db.add(db_category)
    await db.commit()
    await db.refresh(db_category)

    return db_category


@router.get("/")
async def get_customer_categories(
    page: int = 1,
    limit: int = 50,
    search_string: Optional[str] = None,
    current_user: User = Depends(employee_order_booker_required_from_session()),
    db: AsyncSession = Depends(get_db)
):
    """
    Get all customer categories with pagination
    Search by main_category name
    Each category includes all its sub-categories and options
    """
    skip = (page - 1) * limit

    base_statement = select(CustomerCategory)

    # Search by main_category
    if search_string and search_string.strip():
        search_pattern = f"%{search_string.strip()}%"
        base_statement = base_statement.where(CustomerCategory.main_category.ilike(search_pattern))

    count_statement = select(CustomerCategory.id)
    if search_string and search_string.strip():
        search_pattern = f"%{search_string.strip()}%"
        count_statement = count_statement.where(CustomerCategory.main_category.ilike(search_pattern))

    count_result = await db.execute(count_statement)
    total_count = len(count_result.scalars().all())

    statement = base_statement.order_by(CustomerCategory.created_at, CustomerCategory.id).offset(skip).limit(limit)
    result = await db.execute(statement)
    categories = result.scalars().all()

    total_pages = (total_count + limit - 1) // limit if limit > 0 else 1

    response_data = {
        'data': [
            {
                "id": str(cat.id),
                "main_category": cat.main_category,
                "sub_categories": [_sub_category_dict(sc) for sc in cat.sub_categories],
                "branch": cat.branch or "",
                "dtf_enabled": bool(cat.dtf_enabled),
                "dye_rate_single": float(cat.dye_rate_single),
                "dye_rate_qty": float(cat.dye_rate_qty),
                "kit_role": cat.kit_role,
                "kit_flat_charge": float(cat.kit_flat_charge) if cat.kit_flat_charge is not None else None,
                "created_at": cat.created_at.isoformat() if cat.created_at else None
            }
            for cat in categories
        ],
        'page': page,
        'limit': limit,
        'total': total_count,
        'totalPages': total_pages
    }

    return response_data


@router.get("/grouped")
async def get_grouped_customer_categories(
    branch: Optional[str] = None,
    current_user: User = Depends(employee_order_booker_required_from_session()),
    db: AsyncSession = Depends(get_db)
):
    """
    Get customer categories in grouped format for dropdown
    Response format:
    [
      {
        "main_category": "T-Shirt",
        "id": "uuid",
        "sub_categories": [
          {
            "sub_category": "Neck",
            "options": ["Round", "V-Neck", "Sherwani"]
          }
        ],
        "ideal_prices": {
          "Round Neck|Half|Polyzone 130gsm": {"1": 950, "5": 880},
          "Round Neck|Full|Polyzone 160gsm": {"1": 1400}
        }
      }
    ]
    """
    statement = select(CustomerCategory)

    if branch:
        statement = statement.where(CustomerCategory.branch == branch)

    statement = statement.order_by(CustomerCategory.created_at)

    result = await db.execute(statement)
    categories = result.scalars().all()

    # Fetch all ideal prices for these categories in one query
    if categories:
        category_ids = [cat.id for cat in categories]
        prices_statement = select(IdealPrice).where(IdealPrice.category_id.in_(category_ids))
        prices_result = await db.execute(prices_statement)
        all_prices = prices_result.scalars().all()

        # Group prices by category_id -> combination -> { min_qty: price }
        prices_by_category = {}
        for price in all_prices:
            if price.category_id not in prices_by_category:
                prices_by_category[price.category_id] = {}
            combo_prices = prices_by_category[price.category_id].setdefault(price.options_combination, {})
            combo_prices[str(price.min_qty)] = float(price.price)
    else:
        prices_by_category = {}

    # Fetch all price modifiers for these categories in one query
    if categories:
        modifiers_statement = select(PriceModifier).where(PriceModifier.category_id.in_(category_ids))
        modifiers_result = await db.execute(modifiers_statement)
        all_modifiers = modifiers_result.scalars().all()

        # Group modifiers by category_id -> sub_category -> option -> { type, value }
        modifiers_by_category = {}
        for m in all_modifiers:
            cat_modifiers = modifiers_by_category.setdefault(m.category_id, {})
            sub_modifiers = cat_modifiers.setdefault(m.sub_category, {})
            sub_modifiers[m.option_value] = {"type": m.adjustment_type, "value": float(m.value)}
    else:
        modifiers_by_category = {}

    grouped_list = [
        {
            "id": str(cat.id),
            "main_category": cat.main_category,
            "sub_categories": [_sub_category_dict(sc) for sc in cat.sub_categories],
            "ideal_prices": prices_by_category.get(cat.id, {}),
            "modifiers": modifiers_by_category.get(cat.id, {}),
            # None = no mockup charge for this category
            "mockup_charge": float(cat.mockup_charge) if cat.mockup_charge is not None else None,
            # True = the DTF logos box shows for this category (Hoodie, Jacket)
            "dtf_enabled": bool(cat.dtf_enabled),
            # Dye lines' rate multiplier: 1-4 pcs / 5-15 pcs of dye (16+ = normal)
            "dye_rate_single": float(cat.dye_rate_single),
            "dye_rate_qty": float(cat.dye_rate_qty),
            # Kit: "jersey" / "short" / "trouser" / None, and the kit flat (Jersey / Short)
            "kit_role": cat.kit_role,
            "kit_flat_charge": float(cat.kit_flat_charge) if cat.kit_flat_charge is not None else None
        }
        for cat in categories
    ]

    return {"data": grouped_list}


@router.get("/{category_id}", response_model=CustomerCategoryRead)
async def get_customer_category(
    category_id: UUID,
    current_user: User = Depends(employee_order_booker_required_from_session()),
    db: AsyncSession = Depends(get_db)
):
    """Get a specific customer category by ID"""
    result = await db.execute(
        select(CustomerCategory).where(CustomerCategory.id == category_id)
    )
    category = result.scalar_one_or_none()

    if not category:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer category not found"
        )

    return category


@router.put("/{category_id}", response_model=CustomerCategoryRead)
async def update_customer_category(
    category_id: UUID,
    category_update: CustomerCategoryUpdate,
    current_user: User = Depends(employee_required_from_session()),
    db: AsyncSession = Depends(get_db)
):
    """Update a customer category - replaces all sub-categories and options"""
    result = await db.execute(
        select(CustomerCategory).where(CustomerCategory.id == category_id)
    )
    category = result.scalar_one_or_none()

    if not category:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer category not found"
        )

    update_data = category_update.model_dump(exclude_unset=True)
    if update_data.get('mockup_charge') is not None and update_data['mockup_charge'] < 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Flat charges cannot be negative")
    if update_data.get('dtf_enabled', False) is None:
        update_data.pop('dtf_enabled')  # column is NOT NULL - null means "leave as is"
    for key in ('dye_rate_single', 'dye_rate_qty'):
        if key in update_data and update_data[key] is None:
            update_data.pop(key)  # NOT NULL - null means "leave as is"
    _check_dye_rates(update_data.get('dye_rate_single'), update_data.get('dye_rate_qty'))
    if 'kit_role' in update_data or 'kit_flat_charge' in update_data:
        update_data['kit_role'], update_data['kit_flat_charge'] = _check_kit(
            update_data.get('kit_role', category.kit_role), update_data.get('kit_flat_charge', category.kit_flat_charge))

    # Convert sub_categories to list of dicts if present
    # Keep the order: sub_category first, then options
    if 'sub_categories' in update_data and update_data['sub_categories']:
        update_data['sub_categories'] = [_sub_category_dict(sc) for sc in update_data['sub_categories']]

    for field, value in update_data.items():
        setattr(category, field, value)

    db.add(category)
    await db.commit()
    await db.refresh(category)

    return category


@router.delete("/{category_id}")
async def delete_customer_category(
    category_id: UUID,
    current_user: User = Depends(employee_required_from_session()),
    db: AsyncSession = Depends(get_db)
):
    """Delete a customer category"""
    result = await db.execute(
        select(CustomerCategory).where(CustomerCategory.id == category_id)
    )
    category = result.scalar_one_or_none()

    if not category:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer category not found"
        )

    await db.delete(category)
    await db.commit()

    return {"message": "Customer category deleted successfully"}


@router.delete("/bulk")
async def delete_customer_categories_bulk(
    category_ids: List[UUID],
    current_user: User = Depends(employee_required_from_session()),
    db: AsyncSession = Depends(get_db)
):
    """Delete multiple customer categories by IDs"""
    from sqlalchemy import delete as sql_delete
    
    await db.execute(
        sql_delete(CustomerCategory).where(CustomerCategory.id.in_(category_ids))
    )
    await db.commit()

    return {"message": f"{len(category_ids)} customer categories deleted successfully"}
