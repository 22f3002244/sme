"""SortMyEntries database models (SQLAlchemy 2.0, PostgreSQL). Money is stored in paise."""
from __future__ import annotations

import enum
import os
import uuid
from datetime import datetime, timezone

from cryptography.fernet import Fernet
from sqlalchemy import (BigInteger, CheckConstraint, DateTime, Enum, ForeignKey, Index,
                        MetaData, String, Text, TypeDecorator, func, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

MAX_MARKUP_PERCENT = 10


class EncryptedText(TypeDecorator):
    impl = Text
    cache_ok = True

    def __init__(self):
        key = os.getenv("DATA_ENCRYPTION_KEY")
        if not key:
            raise RuntimeError("Set DATA_ENCRYPTION_KEY to a Fernet key before starting the app.")
        try:
            self.fernet = Fernet(key.encode())
        except ValueError as exc:
            raise RuntimeError("DATA_ENCRYPTION_KEY must be a valid Fernet key.") from exc
        super().__init__()

    def process_bind_param(self, value, dialect):
        return self.fernet.encrypt(value.encode()).decode() if value is not None else None

    def process_result_value(self, value, dialect):
        return self.fernet.decrypt(value.encode()).decode() if value is not None else None


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    })
    type_annotation_map = {datetime: DateTime(timezone=True)}


def pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid.uuid4)


def fk(target: str, **kw) -> Mapped[uuid.UUID]:
    return mapped_column(ForeignKey(target, ondelete="RESTRICT"), index=True, **kw)


def enum_col(cls: type[enum.Enum], **kw):
    return mapped_column(Enum(cls, native_enum=False, create_constraint=True, length=32,
                              name=cls.__name__.lower(),
                              values_callable=lambda e: [m.value for m in e]), **kw)


def created() -> Mapped[datetime]:
    return mapped_column(default=utcnow, server_default=func.now())


# ---------- enums ----------
class Role(enum.Enum):
    USER = "user"
    ADMIN = "admin"

class Category(enum.Enum):
    CONCERTS = "concerts"
    CRICKET = "cricket"
    COMEDY = "comedy"
    MOVIES = "movies"
    FESTIVALS = "festivals"

class DeliveryFormat(enum.Enum):
    APP_TRANSFER = "app"
    QR_FORWARD = "qr"
    PDF = "pdf"
    COURIER = "post"

class ListingStatus(enum.Enum):
    IN_REVIEW = "in_review"
    LIVE = "live"
    RESERVED = "reserved"
    SOLD = "sold"
    REJECTED = "rejected"
    REMOVED = "removed"

class OrderStatus(enum.Enum):
    PENDING_PAYMENT = "pending_payment"
    AWAITING_TRANSFER = "awaiting_transfer"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    PAYOUT_PENDING = "payout_pending"
    COMPLETED = "completed"
    DISPUTED = "disputed"
    REFUNDED = "refunded"
    CANCELLED = "cancelled"

class PaymentStatus(enum.Enum):
    CREATED = "created"
    HELD = "held"
    RELEASED = "released"
    REFUND_PENDING = "refund_pending"
    REFUNDED = "refunded"
    FAILED = "failed"

class PayoutStatus(enum.Enum):
    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"

class DisputeStatus(enum.Enum):
    OPEN = "open"
    REFUND_BUYER = "refund_buyer"
    PAY_SELLER = "pay_seller"


# ---------- users ----------
class User(Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = pk()
    google_sub: Mapped[str] = mapped_column(String(255), unique=True)  # Google sign-in only, no passwords
    email: Mapped[str] = mapped_column(String(320), unique=True)
    full_name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(20))
    city: Mapped[str | None] = mapped_column(String(80))
    upi_id: Mapped[str | None] = mapped_column(EncryptedText())
    cashfree_vendor_id: Mapped[str | None] = mapped_column(String(80), unique=True)
    role: Mapped[Role] = enum_col(Role, default=Role.USER)
    phone_verified_at: Mapped[datetime | None]
    id_verified_at: Mapped[datetime | None]
    notify_email: Mapped[bool] = mapped_column(default=True)
    notify_sms: Mapped[bool] = mapped_column(default=True)
    notify_whatsapp: Mapped[bool] = mapped_column(default=False)
    notify_new_listings: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = created()

    listings: Mapped[list[Listing]] = relationship(back_populates="seller")
    orders: Mapped[list[Order]] = relationship(back_populates="buyer")


# ---------- listings and verification ----------
_ACTIVE_LISTING = text("status IN ('in_review','live','reserved','sold')")

class Listing(Base):
    __tablename__ = "listings"
    __table_args__ = (
        CheckConstraint("quantity BETWEEN 1 AND 6", name="quantity"),
        CheckConstraint("paid_unit_paise > 0", name="paid_positive"),
        CheckConstraint(f"markup_percent BETWEEN 0 AND {MAX_MARKUP_PERCENT}", name="markup_range"),
        # the price cap, enforced by the database itself
        CheckConstraint(f"unit_price_paise * 100 <= paid_unit_paise * {100 + MAX_MARKUP_PERCENT}", name="price_cap"),
        # one booking can only be listed once at a time
        Index("uq_listings_active_booking", "booking_platform", "booking_ref", unique=True,
              postgresql_where=_ACTIVE_LISTING, sqlite_where=_ACTIVE_LISTING),
        Index("ix_listings_search", "status", "city", "category", "event_at"),
    )
    id: Mapped[uuid.UUID] = pk()
    seller_id: Mapped[uuid.UUID] = fk("users.id")
    event_name: Mapped[str] = mapped_column(String(200))
    category: Mapped[Category] = enum_col(Category)
    city: Mapped[str] = mapped_column(String(80))
    venue: Mapped[str] = mapped_column(String(200))
    event_at: Mapped[datetime]
    seat: Mapped[str] = mapped_column(String(120))
    quantity: Mapped[int] = mapped_column(default=1)  # sold together
    booking_platform: Mapped[str] = mapped_column(String(60))
    booking_ref: Mapped[str] = mapped_column(String(100))
    delivery_format: Mapped[DeliveryFormat] = enum_col(DeliveryFormat)
    paid_unit_paise: Mapped[int] = mapped_column(BigInteger)
    markup_percent: Mapped[int]
    unit_price_paise: Mapped[int] = mapped_column(BigInteger)
    verification_code: Mapped[str] = mapped_column(String(16))  # shown on screen during recording
    status: Mapped[ListingStatus] = enum_col(ListingStatus, default=ListingStatus.IN_REVIEW)
    created_at: Mapped[datetime] = created()

    seller: Mapped[User] = relationship(back_populates="listings")
    recordings: Mapped[list[ProofRecording]] = relationship(back_populates="listing")
    reviews: Mapped[list[ListingReview]] = relationship(back_populates="listing")


class ProofRecording(Base):
    __tablename__ = "proof_recordings"
    id: Mapped[uuid.UUID] = pk()
    listing_id: Mapped[uuid.UUID] = fk("listings.id")
    storage_key: Mapped[str] = mapped_column(String(500))     # private object storage, never a public URL
    sha256: Mapped[str] = mapped_column(String(64), unique=True)  # blocks re-uploading the same file
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    purge_after: Mapped[datetime | None]
    purged_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created()
    listing: Mapped[Listing] = relationship(back_populates="recordings")


class ListingReview(Base):
    __tablename__ = "listing_reviews"
    id: Mapped[uuid.UUID] = pk()
    listing_id: Mapped[uuid.UUID] = fk("listings.id")
    admin_id: Mapped[uuid.UUID] = fk("users.id")
    approved: Mapped[bool]
    name_matches: Mapped[bool] = mapped_column(default=False)
    event_matches: Mapped[bool] = mapped_column(default=False)
    booking_ref_matches: Mapped[bool] = mapped_column(default=False)
    price_matches: Mapped[bool] = mapped_column(default=False)
    code_visible: Mapped[bool] = mapped_column(default=False)
    no_editing_signs: Mapped[bool] = mapped_column(default=False)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created()
    listing: Mapped[Listing] = relationship(back_populates="reviews")


# ---------- orders and money ----------
_OPEN_ORDER = text("status NOT IN ('refunded','cancelled')")

class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("subtotal_paise > 0", name="subtotal_positive"),
        CheckConstraint("buyer_fee_paise >= 0", name="buyer_fee_nonnegative"),
        CheckConstraint("seller_fee_paise >= 0 AND seller_fee_paise < subtotal_paise",
                        name="seller_fee_range"),
        CheckConstraint("total_paise > 0", name="total_positive"),
        CheckConstraint("total_paise = subtotal_paise + buyer_fee_paise", name="buyer_total"),
        CheckConstraint("buyer_fee_percent BETWEEN 0 AND 100", name="buyer_fee_percent"),
        CheckConstraint("seller_fee_percent BETWEEN 0 AND 100", name="seller_fee_percent"),
        # two buyers can never hold the same listing
        Index("uq_orders_open_listing", "listing_id", unique=True,
              postgresql_where=_OPEN_ORDER, sqlite_where=_OPEN_ORDER),
    )
    id: Mapped[uuid.UUID] = pk()
    listing_id: Mapped[uuid.UUID] = fk("listings.id")
    buyer_id: Mapped[uuid.UUID] = fk("users.id")
    transfer_to: Mapped[str] = mapped_column(String(320))  # buyer phone or email on the booking app
    subtotal_paise: Mapped[int] = mapped_column(BigInteger)
    buyer_fee_paise: Mapped[int] = mapped_column(BigInteger)
    seller_fee_paise: Mapped[int] = mapped_column(BigInteger)
    buyer_fee_percent: Mapped[int]
    seller_fee_percent: Mapped[int]
    total_paise: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[OrderStatus] = enum_col(OrderStatus, default=OrderStatus.PENDING_PAYMENT, index=True)
    transfer_due_at: Mapped[datetime | None]
    transferred_at: Mapped[datetime | None]
    confirmed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created()

    buyer: Mapped[User] = relationship(back_populates="orders")
    listing: Mapped[Listing] = relationship()
    payment: Mapped[Payment | None] = relationship(back_populates="order")
    payout: Mapped[Payout | None] = relationship(back_populates="order")
    events: Mapped[list[OrderEvent]] = relationship(back_populates="order", order_by="OrderEvent.created_at")


class Payment(Base):
    """Buyer money, held by a licensed payment aggregator."""
    __tablename__ = "payments"
    id: Mapped[uuid.UUID] = pk()
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), unique=True)
    provider: Mapped[str] = mapped_column(String(40))
    provider_payment_id: Mapped[str] = mapped_column(String(120), unique=True)  # makes webhooks idempotent
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    method: Mapped[str] = mapped_column(String(30))
    status: Mapped[PaymentStatus] = enum_col(PaymentStatus, default=PaymentStatus.CREATED)
    created_at: Mapped[datetime] = created()
    order: Mapped[Order] = relationship(back_populates="payment")


class Payout(Base):
    """Seller payment, issued by an admin. unique order_id means an order is never paid twice."""
    __tablename__ = "payouts"
    __table_args__ = (CheckConstraint("amount_paise > 0", name="amount_positive"),)
    id: Mapped[uuid.UUID] = pk()
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), unique=True)
    seller_id: Mapped[uuid.UUID] = fk("users.id")
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    upi_id: Mapped[str] = mapped_column(EncryptedText())  # snapshot at time of payout
    status: Mapped[PayoutStatus] = enum_col(PayoutStatus, default=PayoutStatus.PENDING, index=True)
    issued_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    utr: Mapped[str | None] = mapped_column(String(64), unique=True)
    paid_at: Mapped[datetime | None]
    cashfree_released_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created()
    order: Mapped[Order] = relationship(back_populates="payout")


class TransferProof(Base):
    __tablename__ = "transfer_proofs"
    id: Mapped[uuid.UUID] = pk()
    order_id: Mapped[uuid.UUID] = fk("orders.id")
    storage_key: Mapped[str | None] = mapped_column(String(500))
    courier_tracking: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = created()


class Dispute(Base):
    __tablename__ = "disputes"
    id: Mapped[uuid.UUID] = pk()
    order_id: Mapped[uuid.UUID] = fk("orders.id")
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[DisputeStatus] = enum_col(DisputeStatus, default=DisputeStatus.OPEN, index=True)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    resolution_note: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created()


class OrderEvent(Base):
    """Append-only timeline shown on the order page, and the audit trail."""
    __tablename__ = "order_events"
    id: Mapped[uuid.UUID] = pk()
    order_id: Mapped[uuid.UUID] = fk("orders.id")
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))  # null = system
    message: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = created()
    order: Mapped[Order] = relationship(back_populates="events")
