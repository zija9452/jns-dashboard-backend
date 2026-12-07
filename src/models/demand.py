from sqlmodel import SQLModel, Field
from typing import Optional, List
from sqlalchemy import Column
from sqlalchemy.dialects.postgresql import JSONB
from datetime import datetime
import uuid


class Demand(SQLModel, table=True):
    __tablename__ = "demands"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    demand_text: str = Field(max_length=255)
    demand_item_id: Optional[uuid.UUID] = Field(default=None, foreign_key="demand_items.id", index=True)
    category: Optional[str] = Field(default=None, max_length=100)
    customer_name: Optional[str] = Field(default=None, max_length=100)
    customer_phone: Optional[str] = Field(default=None, max_length=20)
    # Optional article pictures (Cloudinary URLs), max 5. The old single
    # image_url column is still in the DB but no longer used (copied in here).
    image_urls: List[str] = Field(
        default_factory=list,
        sa_column=Column(JSONB, nullable=False, default=list)
    )
    created_by: uuid.UUID = Field(foreign_key="users.id", index=True)
    created_at: datetime = Field(default_factory=datetime.now, index=True)
    updated_at: datetime = Field(default_factory=datetime.now, index=True)


class DemandRead(SQLModel):
    id: uuid.UUID
    demand_text: str
    demand_item_id: Optional[uuid.UUID]
    category: Optional[str]
    customer_name: Optional[str]
    customer_phone: Optional[str]
    image_urls: List[str] = []
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class DemandCreate(SQLModel):
    demand_text: str
    category: str
    demand_item_id: Optional[uuid.UUID] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    image_urls: List[str] = []


class DemandUpdate(SQLModel):
    demand_text: Optional[str] = None
    category: Optional[str] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    image_urls: Optional[List[str]] = None
