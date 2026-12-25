"""SortMyEntries database models (SQLAlchemy 2.0, PostgreSQL/SQLite). Money is stored in paise."""
from __future__ import annotations

import enum
import os
import uuid
from datetime import datetime, time, timezone

from cryptography.fernet import Fernet
from sqlalchemy import (BigInteger, CheckConstraint, DateTime, Enum, ForeignKey, Index,
                        MetaData, String, Text, Time, TypeDecorator, func, text)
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
    SPORT = "sport"
    COMEDY = "comedy"
    MOVIES = "movies"
    FESTIVALS = "festivals"


class DeliveryFormat(enum.Enum):
    APP_TRANSFER = "app"
    QR_FORWARD = "qr"
    PDF = "pdf"
    COURIER = "post"


class AskStatus(enum.Enum):
    OPEN = "open"
    LOCKED = "locked"
    FULFILLED = "fulfilled"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class QuoteStatus(enum.Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"
    SOLD = "sold"


class OrderStatus(enum.Enum):
    AWAITING_AVAILABILITY = "awaiting_availability"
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


class ProofUploader(enum.Enum):
    SELLER = "seller"
    BUYER = "buyer"


class ProofKind(enum.Enum):
    VIDEO = "video"
    IMAGE = "image"
    PDF = "pdf"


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
    seller_approved: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    is_suspended: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    phone_verified_at: Mapped[datetime | None]
    id_verified_at: Mapped[datetime | None]
    notify_email: Mapped[bool] = mapped_column(default=True)
    notify_sms: Mapped[bool] = mapped_column(default=True)
    notify_whatsapp: Mapped[bool] = mapped_column(default=False)
    notify_new_listings: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = created()

    asks: Mapped[list[BuyerAsk]] = relationship(back_populates="buyer")
    quotes: Mapped[list[SellerQuote]] = relationship(back_populates="seller")
    orders: Mapped[list[Order]] = relationship(back_populates="buyer")

    @property
    def is_verified_seller(self) -> bool:
        return bool(self.is_seller_ready and self.seller_approved and not self.is_suspended)

    @property
    def is_seller_ready(self) -> bool:
        return bool(self.phone and self.upi_id and self.cashfree_vendor_id)


# ---------- buyer asks, seller quotes, and proof recordings ----------
class BuyerAsk(Base):
    __tablename__ = "buyer_asks"
    __table_args__ = (
        CheckConstraint("quantity BETWEEN 1 AND 6", name="ask_quantity"),
        CheckConstraint("budget_unit_paise > 0", name="ask_budget_positive"),
        Index("ix_buyer_asks_search", "status", "city", "category", "event_at"),
    )
    id: Mapped[uuid.UUID] = pk()
    buyer_id: Mapped[uuid.UUID] = fk("users.id")
    event_name: Mapped[str] = mapped_column(String(200))
    category: Mapped[Category] = enum_col(Category)
    city: Mapped[str] = mapped_column(String(80))
    venue: Mapped[str] = mapped_column(String(200), default="")
    event_at: Mapped[datetime]
    ticket_category: Mapped[str] = mapped_column(String(120))  # e.g. GA, VIP, Lounge
    quantity: Mapped[int] = mapped_column(default=1)
    budget_unit_paise: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[AskStatus] = enum_col(AskStatus, default=AskStatus.OPEN, index=True)
    created_at: Mapped[datetime] = created()

    buyer: Mapped[User] = relationship(back_populates="asks")
    quotes: Mapped[list[SellerQuote]] = relationship(back_populates="ask", order_by="SellerQuote.created_at.desc()")


_ACTIVE_QUOTE = text("status IN ('pending','accepted','sold')")


class SellerQuote(Base):
    __tablename__ = "seller_quotes"
    __table_args__ = (
        CheckConstraint("quantity BETWEEN 1 AND 6", name="quote_quantity"),
        CheckConstraint("paid_unit_paise > 0", name="quote_paid_positive"),
        CheckConstraint(f"markup_percent BETWEEN 0 AND {MAX_MARKUP_PERCENT}", name="quote_markup_range"),
        # Anti-inflated resale cap enforced by the database itself
        CheckConstraint(f"unit_price_paise * 100 <= paid_unit_paise * {100 + MAX_MARKUP_PERCENT}", name="quote_price_cap"),
        Index("uq_quotes_active_booking", "booking_platform", "booking_ref", unique=True,
              postgresql_where=_ACTIVE_QUOTE, sqlite_where=_ACTIVE_QUOTE),
    )
    id: Mapped[uuid.UUID] = pk()
    ask_id: Mapped[uuid.UUID] = fk("buyer_asks.id")
    seller_id: Mapped[uuid.UUID] = fk("users.id")
    event_name: Mapped[str] = mapped_column(String(200))
    event_time: Mapped[time | None] = mapped_column(Time)
    ticket_type: Mapped[str] = mapped_column(String(120))
    quantity: Mapped[int] = mapped_column(default=1)
    booking_platform: Mapped[str] = mapped_column(String(60))
    booking_ref: Mapped[str] = mapped_column(String(100))
    delivery_format: Mapped[DeliveryFormat] = enum_col(DeliveryFormat)
    paid_unit_paise: Mapped[int] = mapped_column(BigInteger)
    markup_percent: Mapped[int]
    unit_price_paise: Mapped[int] = mapped_column(BigInteger)
    verification_code: Mapped[str] = mapped_column(String(16))
    masking_confirmed: Mapped[bool] = mapped_column(default=False)
    status: Mapped[QuoteStatus] = enum_col(QuoteStatus, default=QuoteStatus.PENDING, index=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created()

    ask: Mapped[BuyerAsk] = relationship(back_populates="quotes")
    seller: Mapped[User] = relationship(back_populates="quotes")
    recordings: Mapped[list[ProofRecording]] = relationship(back_populates="quote")


class ProofRecording(Base):
    __tablename__ = "proof_recordings"
    id: Mapped[uuid.UUID] = pk()
    quote_id: Mapped[uuid.UUID] = fk("seller_quotes.id")
    storage_key: Mapped[str] = mapped_column(String(500))     # private object storage, never a public URL
    sha256: Mapped[str] = mapped_column(String(64), unique=True)  # blocks re-uploading the same file
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    purge_after: Mapped[datetime | None]
    purged_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created()

    quote: Mapped[SellerQuote] = relationship(back_populates="recordings")


# ---------- orders, delivery, and money ----------
_OPEN_ORDER = text("status NOT IN ('refunded','cancelled')")


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("subtotal_paise > 0", name="subtotal_positive"),
        CheckConstraint("delivery_fee_paise >= 0", name="delivery_fee_nonnegative"),
        CheckConstraint("buyer_fee_paise >= 0", name="buyer_fee_nonnegative"),
        CheckConstraint("seller_fee_paise >= 0 AND seller_fee_paise < subtotal_paise",
                        name="seller_fee_range"),
        CheckConstraint("total_paise > 0", name="total_positive"),
        CheckConstraint("total_paise = subtotal_paise + delivery_fee_paise + buyer_fee_paise",
                        name="buyer_total"),
        CheckConstraint("buyer_fee_percent BETWEEN 0 AND 100", name="buyer_fee_percent"),
        CheckConstraint("seller_fee_percent BETWEEN 0 AND 100", name="seller_fee_percent"),
        Index("uq_orders_open_quote", "quote_id", unique=True,
              postgresql_where=_OPEN_ORDER, sqlite_where=_OPEN_ORDER),
    )
    id: Mapped[uuid.UUID] = pk()
    quote_id: Mapped[uuid.UUID] = fk("seller_quotes.id")
    ask_id: Mapped[uuid.UUID] = fk("buyer_asks.id")
    buyer_id: Mapped[uuid.UUID] = fk("users.id")
    transfer_to: Mapped[str] = mapped_column(String(320))
    delivery_address: Mapped[str | None] = mapped_column(Text)
    subtotal_paise: Mapped[int] = mapped_column(BigInteger)
    delivery_fee_paise: Mapped[int] = mapped_column(BigInteger, default=0)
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
    quote: Mapped[SellerQuote] = relationship()
    ask: Mapped[BuyerAsk] = relationship()
    payment: Mapped[Payment | None] = relationship(back_populates="order")
    payout: Mapped[Payout | None] = relationship(back_populates="order")
    porter_booking: Mapped[PorterBooking | None] = relationship(back_populates="order")
    events: Mapped[list[OrderEvent]] = relationship(back_populates="order", order_by="OrderEvent.created_at")


class PorterBooking(Base):
    """Porter courier booking for physical ticket delivery."""
    __tablename__ = "porter_bookings"
    id: Mapped[uuid.UUID] = pk()
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), unique=True)
    porter_order_id: Mapped[str] = mapped_column(String(100), unique=True)
    pickup_address: Mapped[str] = mapped_column(Text)
    drop_address: Mapped[str] = mapped_column(Text)
    pickup_phone: Mapped[str] = mapped_column(String(20))
    drop_phone: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(40), default="booked")
    tracking_url: Mapped[str | None] = mapped_column(String(500))
    estimated_fee_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = created()

    order: Mapped[Order] = relationship(back_populates="porter_booking")


class Payment(Base):
    """Buyer money, held by a licensed payment aggregator."""
    __tablename__ = "payments"
    id: Mapped[uuid.UUID] = pk()
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), unique=True)
    provider: Mapped[str] = mapped_column(String(40))
    provider_payment_id: Mapped[str] = mapped_column(String(120), unique=True)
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
    upi_id: Mapped[str] = mapped_column(EncryptedText())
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
    uploaded_by: Mapped[ProofUploader] = enum_col(
        ProofUploader, default=ProofUploader.SELLER, server_default="seller"
    )
    kind: Mapped[ProofKind] = enum_col(
        ProofKind, default=ProofKind.IMAGE, server_default="image"
    )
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
    order: Mapped[Order] = relationship()


class OrderEvent(Base):
    """Append-only timeline shown on the order page, and the audit trail."""
    __tablename__ = "order_events"
    id: Mapped[uuid.UUID] = pk()
    order_id: Mapped[uuid.UUID] = fk("orders.id")
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))  # null = system
    message: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = created()
    order: Mapped[Order] = relationship(back_populates="events")


class AdminAuditLog(Base):
    __tablename__ = "admin_audit_logs"
    __table_args__ = (
        Index("ix_admin_audit_logs_created_at", "created_at"),
        Index("ix_admin_audit_logs_admin_id_created_at", "admin_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = pk()
    admin_id: Mapped[uuid.UUID] = fk("users.id")
    action: Mapped[str] = mapped_column(String(80))
    target_type: Mapped[str] = mapped_column(String(40))
    target_id: Mapped[str] = mapped_column(String(36))
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = created()
    admin: Mapped[User] = relationship()


class OperationalEvent(Base):
    __tablename__ = "operational_events"
    __table_args__ = (
        Index("ix_operational_events_source_created_at", "source", "created_at"),
    )
    id: Mapped[uuid.UUID] = pk()
    source: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20))
    summary: Mapped[str] = mapped_column(String(500))
    reference: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = created()
