"""Reverse-marketplace order flow. Call each inside a transaction:
    with SessionLocal.begin() as s: accept_quote(s, ...)

Callers must take user ids from the signed-in session, never from the request body.
"""
import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select

from models import (
    AdminAuditLog,
    AskStatus,
    BuyerAsk,
    DeliveryFormat,
    Dispute,
    DisputeStatus,
    PaymentStatus,
    MAX_MARKUP_PERCENT,
    Order,
    OrderEvent,
    OrderStatus,
    OperationalEvent,
    Payment,
    PaymentStatus,
    Payout,
    PayoutStatus,
    PorterBooking,
    QuoteStatus,
    Role,
    SellerQuote,
    User,
    utcnow,
)

TRANSFER_WINDOW = timedelta(hours=2)
BUYER_PLATFORM_FEE_PERCENT = 5
SELLER_PLATFORM_FEE_PERCENT = 3
DEFAULT_PORTER_DELIVERY_FEE_PAISE = 15000  # ₹150
IST = ZoneInfo("Asia/Kolkata")


def porter_delivery_fee_paise() -> int:
    raw = os.getenv("PORTER_DELIVERY_FEE_PAISE", str(DEFAULT_PORTER_DELIVERY_FEE_PAISE))
    try:
        value = int(raw)
        return max(value, 0)
    except ValueError:
        return DEFAULT_PORTER_DELIVERY_FEE_PAISE


class FlowError(Exception):
    pass


def price_for(paid_unit_paise: int, markup_percent: int) -> int:
    """Rounded down to a whole rupee, same as the web pages."""
    return paid_unit_paise * (100 + markup_percent) // 10000 * 100


def percentage_fee(subtotal_paise: int, percent: int) -> int:
    """Calculate a percentage fee in paise, rounded to the nearest paise."""
    return (subtotal_paise * percent + 50) // 100


def _lock(s, model, id_):
    row = s.scalar(select(model).where(model.id == id_).with_for_update()
                   .execution_options(populate_existing=True))
    if row is None:
        raise FlowError(f"{model.__name__} not found")
    return row


def _require(condition, message):
    if not condition:
        raise FlowError(message)


def _admin(s, admin_id):
    user = s.get(User, admin_id)
    _require(user and user.role is Role.ADMIN, "Admin only")


def _log(s, order, message, actor_id=None):
    s.add(OrderEvent(order_id=order.id, actor_id=actor_id, message=message))


def audit_admin_action(s, admin_id, action, target_type, target_id, reason):
    normalized_reason = (reason or "").strip()
    _require(bool(normalized_reason), "An administrative action reason is required")
    s.add(AdminAuditLog(
        admin_id=admin_id,
        action=action,
        target_type=target_type,
        target_id=str(target_id),
        reason=normalized_reason[:1000],
    ))


def record_operational_event(s, source, status, summary, reference=None):
    s.add(OperationalEvent(
        source=source[:40],
        status=status[:20],
        summary=summary[:500],
        reference=reference[:120] if reference else None,
    ))


def _ist_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=IST)
    return value.astimezone(IST)


def create_ask(s, buyer_id, event_name: str, category, city: str, venue: str,
               event_at, ticket_category: str, quantity: int, budget_unit_paise: int) -> BuyerAsk:
    buyer = _lock(s, User, buyer_id)
    _require(not buyer.is_suspended, "Suspended users cannot post asks")
    _require(1 <= quantity <= 6, "Quantity must be between 1 and 6")
    _require(budget_unit_paise > 0, "Budget per ticket must be positive")
    event_date = _ist_datetime(event_at).date()
    _require(event_date >= utcnow().astimezone(IST).date(),
             "Event date must be today or in the future")
    _require("," not in ticket_category, "Enter one ticket category only")
    ask = BuyerAsk(
        buyer_id=buyer_id,
        event_name=event_name.strip()[:200],
        category=category,
        city=city.strip()[:80],
        venue=venue.strip()[:200],
        event_at=event_at,
        ticket_category=ticket_category.strip()[:120],
        quantity=quantity,
        budget_unit_paise=budget_unit_paise,
        status=AskStatus.OPEN,
    )
    s.add(ask)
    s.flush()
    return ask


def cancel_ask(s, ask_id, buyer_id):
    buyer = _lock(s, User, buyer_id)
    ask = _lock(s, BuyerAsk, ask_id)
    _require(ask.buyer_id == buyer.id, "Not your ask")
    _require(ask.status is AskStatus.OPEN, "Only open asks can be cancelled")
    ask.status = AskStatus.CANCELLED
    pending = s.scalars(select(SellerQuote).where(
        SellerQuote.ask_id == ask.id, SellerQuote.status == QuoteStatus.PENDING
    ).with_for_update()).all()
    for quote in pending:
        quote.status = QuoteStatus.REJECTED
        quote.rejection_reason = "Buyer cancelled the ask."


def submit_quote(s, ask_id, seller_id, ticket_type: str, quantity: int,
                 booking_platform: str, booking_ref: str, delivery_format: DeliveryFormat,
                 paid_unit_paise: int, markup_percent: int, verification_code: str,
                 masking_confirmed: bool, event_time: time, quote_id=None) -> SellerQuote:
    seller = _lock(s, User, seller_id)
    ask = _lock(s, BuyerAsk, ask_id)
    _require(ask.status is AskStatus.OPEN, "This ask is no longer accepting quotes")
    _require(isinstance(event_time, time) and event_time.tzinfo is None,
             "Enter a valid event time")
    ask_date = _ist_datetime(ask.event_at).date()
    quote_event_at = datetime.combine(ask_date, event_time, tzinfo=IST)
    _require(quote_event_at > utcnow(), "Event time must be in the future")
    _require(ask.buyer_id != seller_id, "You cannot quote on your own ask")
    _require(seller and seller.is_verified_seller,
             "Complete seller setup and receive admin approval before quoting")
    _require(masking_confirmed,
             "Confirm that QR codes, barcodes, booking IDs, name, phone, and email are masked")
    _require(1 <= quantity <= ask.quantity, f"Quantity must be between 1 and {ask.quantity}")
    _require(0 <= markup_percent <= MAX_MARKUP_PERCENT,
             f"Markup must be between 0% and {MAX_MARKUP_PERCENT}% to prevent inflated resale")
    _require(paid_unit_paise > 0, "Face value paid must be positive")
    unit_price = price_for(paid_unit_paise, markup_percent)
    _require(unit_price > 0, "Quoted price must be positive")

    quote = SellerQuote(
        id=quote_id,
        ask_id=ask.id,
        seller_id=seller_id,
        event_name=ask.event_name,
        event_time=event_time,
        ticket_type=ticket_type.strip()[:120],
        quantity=quantity,
        booking_platform=booking_platform.strip()[:60],
        booking_ref=booking_ref.strip()[:100],
        delivery_format=delivery_format,
        paid_unit_paise=paid_unit_paise,
        markup_percent=markup_percent,
        unit_price_paise=unit_price,
        verification_code=verification_code.strip()[:16],
        masking_confirmed=True,
        status=QuoteStatus.PENDING,
    )
    s.add(quote)
    s.flush()
    return quote


def reject_quote(s, quote_id, buyer_id, reason: str | None = None):
    quote_ref = s.get(SellerQuote, quote_id)
    _require(quote_ref is not None, "Quote not found")
    buyer = _lock(s, User, buyer_id)
    ask = _lock(s, BuyerAsk, quote_ref.ask_id)
    quote = _lock(s, SellerQuote, quote_id)
    _require(ask.buyer_id == buyer.id, "Only the buyer can reject quotes on this ask")
    _require(quote.status is QuoteStatus.PENDING, "Quote is not pending")
    quote.status = QuoteStatus.REJECTED
    quote.rejection_reason = (reason or "").strip()[:1000] or None


def accept_quote(s, quote_id, buyer_id, transfer_to: str, delivery_address: str | None = None) -> Order:
    quote_ref = s.get(SellerQuote, quote_id)
    _require(quote_ref is not None, "Quote not found")
    user_ids = sorted({buyer_id, quote_ref.seller_id}, key=lambda user_id: user_id.hex)
    users = {user_id: _lock(s, User, user_id) for user_id in user_ids}
    buyer = users[buyer_id]
    seller = users[quote_ref.seller_id]
    _require(not buyer.is_suspended, "Suspended users cannot accept quotes")
    ask = _lock(s, BuyerAsk, quote_ref.ask_id)
    quote = _lock(s, SellerQuote, quote_id)
    _require(ask.buyer_id == buyer.id, "Only the buyer who posted this ask can accept a quote")
    _require(ask.status is AskStatus.OPEN, "This ask is already locked or closed")
    _require(quote.status is QuoteStatus.PENDING, "This quote is no longer available")
    _require(quote.seller_id != buyer_id, "You cannot buy your own ticket")
    _require(seller.is_verified_seller, "Seller is not approved to quote")
    active_recordings = [r for r in quote.recordings if r.purged_at is None]
    _require(active_recordings, "Quote has no active booking proof recording")

    if quote.delivery_format is DeliveryFormat.COURIER:
        _require(delivery_address and len(delivery_address.strip()) >= 10,
                 "Enter a full delivery address for Porter physical ticket delivery")
        delivery_fee = porter_delivery_fee_paise()
        clean_address = delivery_address.strip()[:500]
    else:
        delivery_fee = 0
        clean_address = None

    subtotal = quote.unit_price_paise * quote.quantity
    buyer_fee = percentage_fee(subtotal, BUYER_PLATFORM_FEE_PERCENT)
    seller_fee = percentage_fee(subtotal, SELLER_PLATFORM_FEE_PERCENT)
    buyer_total = subtotal + delivery_fee + buyer_fee
    _require(buyer_total <= 2**63 - 1, "Order total exceeds the supported range")

    order = Order(
        quote_id=quote.id,
        ask_id=ask.id,
        buyer_id=buyer_id,
        transfer_to=transfer_to.strip()[:320],
        delivery_address=clean_address,
        subtotal_paise=subtotal,
        delivery_fee_paise=delivery_fee,
        buyer_fee_paise=buyer_fee,
        seller_fee_paise=seller_fee,
        buyer_fee_percent=BUYER_PLATFORM_FEE_PERCENT,
        seller_fee_percent=SELLER_PLATFORM_FEE_PERCENT,
        total_paise=buyer_total,
        status=OrderStatus.AWAITING_AVAILABILITY,
    )
    s.add(order)
    quote.status = QuoteStatus.ACCEPTED
    ask.status = AskStatus.LOCKED
    s.flush()
    _log(s, order, "Quote accepted and deal locked. Waiting for seller availability confirmation.", buyer_id)
    return order


def release_deal(s, order: Order, reason: str, actor_id=None):
    order.status = OrderStatus.CANCELLED
    order.quote.status = QuoteStatus.REJECTED
    order.quote.rejection_reason = reason
    order.ask.status = AskStatus.OPEN
    _log(s, order, reason, actor_id)


def admin_cancel_order(s, order_id, admin_id, reason: str):
    _admin(s, admin_id)
    order = _lock(s, Order, order_id)
    _require(order.status in (
        OrderStatus.AWAITING_AVAILABILITY,
        OrderStatus.PENDING_PAYMENT,
    ), "Only unpaid orders can be cancelled by an admin")
    release_deal(s, order, f"Cancelled by admin: {reason.strip()[:900]}", admin_id)
    audit_admin_action(s, admin_id, "order_cancelled", "order", order.id, reason)


def admin_refund_order(s, order_id, admin_id, reason: str):
    _admin(s, admin_id)
    order = _lock(s, Order, order_id)
    _require(order.status in (
        OrderStatus.AWAITING_TRANSFER,
        OrderStatus.AWAITING_CONFIRMATION,
    ), "Only delivered-in-progress orders can be manually refunded")
    _require(order.payment and order.payment.status is PaymentStatus.HELD,
             "The order has no held payment to refund")
    _require(order.payout is None, "A payout is already queued for this order")
    order.status = OrderStatus.REFUNDED
    order.quote.status = QuoteStatus.REJECTED
    order.ask.status = AskStatus.OPEN
    order.payment.status = PaymentStatus.REFUND_PENDING
    _log(s, order, f"Admin queued buyer refund: {reason.strip()[:900]}", admin_id)
    audit_admin_action(s, admin_id, "buyer_refund_queued", "order", order.id, reason)


def confirm_availability(s, order_id, seller_id):
    order = _lock(s, Order, order_id)
    _require(order.quote.seller_id == seller_id, "Not your order")
    _require(order.status is OrderStatus.AWAITING_AVAILABILITY,
             "Order is not awaiting availability confirmation")
    order.status = OrderStatus.PENDING_PAYMENT
    _log(s, order, "Seller confirmed ticket availability. Waiting for buyer payment.", seller_id)


def payment_succeeded(s, order_id, provider, provider_payment_id, amount_paise, method):
    """Call only from a signature-verified webhook. Safe to receive twice."""
    order = _lock(s, Order, order_id)
    if s.scalar(select(Payment).where(Payment.provider_payment_id == provider_payment_id)):
        return
    _require(order.status is OrderStatus.PENDING_PAYMENT, "Order is not awaiting payment")
    _require(amount_paise == order.total_paise, "Amount mismatch")
    s.add(Payment(order_id=order.id, provider=provider, provider_payment_id=provider_payment_id,
                  amount_paise=amount_paise, method=method, status=PaymentStatus.HELD))
    order.status = OrderStatus.AWAITING_TRANSFER
    order.transfer_due_at = utcnow() + TRANSFER_WINDOW
    _log(s, order, "Payment held in escrow. Seller notified to deliver ticket.")


def book_porter_and_dispatch(s, order_id, seller_id, porter_order_id: str,
                             pickup_address: str, pickup_phone: str,
                             tracking_url: str | None = None,
                             estimated_fee_paise: int = 0) -> PorterBooking:
    order = _lock(s, Order, order_id)
    _require(order.quote.seller_id == seller_id, "Not your quote")
    _require(order.status is OrderStatus.AWAITING_TRANSFER, "Order is not awaiting delivery")
    _require(order.quote.delivery_format is DeliveryFormat.COURIER,
             "Porter booking is only for physical ticket delivery")
    _require(order.porter_booking is None, "Porter delivery is already booked")

    booking = PorterBooking(
        order_id=order.id,
        porter_order_id=porter_order_id,
        pickup_address=pickup_address.strip()[:500],
        drop_address=order.delivery_address or order.transfer_to,
        pickup_phone=pickup_phone.strip()[:20],
        drop_phone=order.transfer_to[:20],
        status="booked",
        tracking_url=tracking_url,
        estimated_fee_paise=estimated_fee_paise,
    )
    s.add(booking)
    order.status = OrderStatus.AWAITING_CONFIRMATION
    order.transferred_at = utcnow()
    _log(s, order, f"Porter pickup booked ({porter_order_id}). Physical ticket dispatched.", seller_id)
    return booking


def mark_transferred(s, order_id, seller_id):
    order = _lock(s, Order, order_id)
    _require(order.quote.seller_id == seller_id, "Not your quote")
    _require(order.status is OrderStatus.AWAITING_TRANSFER, "Nothing to transfer")
    _require(order.quote.delivery_format is not DeliveryFormat.COURIER,
             "Physical tickets must be dispatched via Porter booking")
    order.status, order.transferred_at = OrderStatus.AWAITING_CONFIRMATION, utcnow()
    _log(s, order, "Seller transferred the ticket via organizer's official transfer feature.", seller_id)


def _queue_payout(s, order):
    seller = order.quote.seller
    _require(seller.is_seller_ready, "Seller payout setup is incomplete")
    order.status = OrderStatus.PAYOUT_PENDING
    s.add(Payout(order_id=order.id, seller_id=seller.id,
                 amount_paise=order.subtotal_paise - order.seller_fee_paise, upi_id=seller.upi_id))


def confirm_receipt(s, order_id, buyer_id):
    """Step 7: Buyer confirms entry at the venue; seller payout is queued."""
    order = _lock(s, Order, order_id)
    _require(order.buyer_id == buyer_id, "Not your order")
    _require(order.status is OrderStatus.AWAITING_CONFIRMATION, "Nothing to confirm")
    order.confirmed_at = utcnow()
    order.ask.status = AskStatus.FULFILLED
    _queue_payout(s, order)
    _log(s, order, "Buyer confirmed entry at the venue. Seller payout queued.", buyer_id)


def issue_payout(s, order_id, admin_id, utr: str, reason: str):
    _admin(s, admin_id)
    order = _lock(s, Order, order_id)
    _require(order.status is OrderStatus.PAYOUT_PENDING, "No payout pending")
    payout = order.payout
    payout.status, payout.utr, payout.issued_by, payout.paid_at = PayoutStatus.PAID, utr, admin_id, utcnow()
    order.payment.status = PaymentStatus.RELEASED
    order.status, order.quote.status = OrderStatus.COMPLETED, QuoteStatus.SOLD
    order.ask.status = AskStatus.FULFILLED
    _log(s, order, f"Payment issued to seller. Ref {utr}", admin_id)
    audit_admin_action(s, admin_id, "payout_confirmed", "order", order.id, reason)


def open_dispute(s, order_id, buyer_id, reason: str):
    order = _lock(s, Order, order_id)
    _require(order.buyer_id == buyer_id, "Not your order")
    _require(order.status is OrderStatus.AWAITING_CONFIRMATION, "Cannot dispute now")
    order.status = OrderStatus.DISPUTED
    s.add(Dispute(order_id=order.id, reason=reason))
    _log(s, order, f"Buyer reported: {reason}", buyer_id)


def _refund(s, order, message, actor_id=None):
    order.status = OrderStatus.REFUNDED
    order.quote.status = QuoteStatus.REJECTED
    order.ask.status = AskStatus.OPEN
    if order.payment:
        order.payment.status = PaymentStatus.REFUND_PENDING
    _log(s, order, message, actor_id)


def resolve_dispute(s, dispute_id, admin_id, refund_buyer: bool, note: str):
    _admin(s, admin_id)
    dispute = _lock(s, Dispute, dispute_id)
    _require(dispute.status is DisputeStatus.OPEN, "Already resolved")
    order = _lock(s, Order, dispute.order_id)
    dispute.status = DisputeStatus.REFUND_BUYER if refund_buyer else DisputeStatus.PAY_SELLER
    dispute.resolved_by, dispute.resolution_note, dispute.resolved_at = admin_id, note, utcnow()
    if refund_buyer:
        _refund(s, order, f"Refunded to buyer: {note}", admin_id)
    else:
        _queue_payout(s, order)
        _log(s, order, f"Dispute closed for seller: {note}", admin_id)
    audit_admin_action(
        s, admin_id,
        "dispute_refunded" if refund_buyer else "dispute_approved_for_seller",
        "dispute", dispute.id, note,
    )


def admin_approve_seller(s, user_id, admin_id, approved: bool, reason: str):
    _admin(s, admin_id)
    user = _lock(s, User, user_id)
    _require(user.id != admin_id and user.role is not Role.ADMIN,
             "Admin accounts cannot be modified from this console")
    if approved:
        _require(user.is_seller_ready, "Seller must complete setup before approval")
        _require(not user.is_suspended, "Unsuspend the account before approving seller access")
        _require(not user.seller_approved, "Seller is already approved")
        user.seller_approved = True
    else:
        _require(user.seller_approved, "Seller is not approved")
        user.seller_approved = False
        pending = s.scalars(select(SellerQuote).where(
            SellerQuote.seller_id == user.id,
            SellerQuote.status == QuoteStatus.PENDING,
        ).with_for_update()).all()
        for quote in pending:
            quote.status = QuoteStatus.REJECTED
            quote.rejection_reason = f"Seller approval revoked: {reason.strip()[:900]}"
    audit_admin_action(
        s, admin_id,
        "seller_approved" if approved else "seller_approval_revoked",
        "user", user.id, reason,
    )


def admin_set_user_suspension(s, user_id, admin_id, suspended: bool, reason: str):
    _admin(s, admin_id)
    user = _lock(s, User, user_id)
    _require(user.id != admin_id and user.role is not Role.ADMIN,
             "Admin accounts cannot be modified from this console")
    _require(user.is_suspended is not suspended,
             "Account is already in the requested state")
    if suspended:
        active_statuses = (
            OrderStatus.AWAITING_AVAILABILITY,
            OrderStatus.PENDING_PAYMENT,
            OrderStatus.AWAITING_TRANSFER,
            OrderStatus.AWAITING_CONFIRMATION,
            OrderStatus.DISPUTED,
            OrderStatus.PAYOUT_PENDING,
        )
        active_order = s.scalar(select(Order.id).outerjoin(
            SellerQuote, Order.quote_id == SellerQuote.id
        ).where(
            or_(Order.buyer_id == user.id, SellerQuote.seller_id == user.id),
            Order.status.in_(active_statuses),
        ).limit(1))
        _require(active_order is None,
                 "Complete or resolve this user's active orders before suspension")
        user.is_suspended = True
        user.seller_approved = False
        pending_quotes = s.scalars(select(SellerQuote).where(
            SellerQuote.seller_id == user.id,
            SellerQuote.status == QuoteStatus.PENDING,
        ).with_for_update()).all()
        for quote in pending_quotes:
            quote.status = QuoteStatus.REJECTED
            quote.rejection_reason = f"Seller account suspended: {reason.strip()[:900]}"
        open_asks = s.scalars(select(BuyerAsk).where(
            BuyerAsk.buyer_id == user.id,
            BuyerAsk.status == AskStatus.OPEN,
        ).with_for_update()).all()
        for ask in open_asks:
            ask.status = AskStatus.CANCELLED
            pending = s.scalars(select(SellerQuote).where(
                SellerQuote.ask_id == ask.id,
                SellerQuote.status == QuoteStatus.PENDING,
            ).with_for_update()).all()
            for quote in pending:
                quote.status = QuoteStatus.REJECTED
                quote.rejection_reason = f"Buyer account suspended: {reason.strip()[:900]}"
    else:
        user.is_suspended = False
    audit_admin_action(
        s, admin_id,
        "user_suspended" if suspended else "user_restored",
        "user", user.id, reason,
    )


def admin_cancel_ask(s, ask_id, admin_id, reason: str):
    _admin(s, admin_id)
    ask = _lock(s, BuyerAsk, ask_id)
    _require(ask.status is AskStatus.OPEN, "Only open asks can be closed")
    ask.status = AskStatus.CANCELLED
    pending = s.scalars(select(SellerQuote).where(
        SellerQuote.ask_id == ask.id,
        SellerQuote.status == QuoteStatus.PENDING,
    ).with_for_update()).all()
    for quote in pending:
        quote.status = QuoteStatus.REJECTED
        quote.rejection_reason = f"Ask closed by admin: {reason.strip()[:900]}"
    audit_admin_action(s, admin_id, "ask_closed", "ask", ask.id, reason)


def admin_reject_quote(s, quote_id, admin_id, reason: str):
    _admin(s, admin_id)
    quote_ref = s.get(SellerQuote, quote_id)
    _require(quote_ref is not None, "Quote not found")
    ask = _lock(s, BuyerAsk, quote_ref.ask_id)
    quote = _lock(s, SellerQuote, quote_id)
    _require(ask.status is AskStatus.OPEN, "Quote is not on an open ask")
    _require(quote.status is QuoteStatus.PENDING, "Only pending quotes can be rejected")
    quote.status = QuoteStatus.REJECTED
    quote.rejection_reason = reason.strip()[:1000]
    audit_admin_action(s, admin_id, "quote_rejected", "quote", quote.id, reason)


def refund_overdue_transfers(s) -> int:
    """Run every few minutes. Refunds orders the seller did not transfer/dispatch in time."""
    overdue = s.scalars(select(Order).where(Order.status == OrderStatus.AWAITING_TRANSFER,
                                            Order.transfer_due_at < utcnow())
                        .with_for_update(skip_locked=True)).all()
    for order in overdue:
        _refund(s, order, "Seller did not deliver in time. Refund started.")
    return len(overdue)


def cancel_unpaid_orders(s, older_than=timedelta(minutes=30)) -> int:
    """Run every few minutes. Releases asks held by abandoned checkouts."""
    stale = s.scalars(select(Order).where(Order.status == OrderStatus.PENDING_PAYMENT,
                                          Order.created_at < utcnow() - older_than)
                      .with_for_update(skip_locked=True)).all()
    for order in stale:
        release_deal(s, order, "Buyer did not complete payment in time. Ask re-opened.")
    return len(stale)


def cancel_unconfirmed_orders(s, older_than=timedelta(minutes=30)) -> int:
    """Release deals where the seller did not confirm availability in time."""
    stale = s.scalars(select(Order).where(
        Order.status == OrderStatus.AWAITING_AVAILABILITY,
        Order.created_at < utcnow() - older_than,
    ).with_for_update(skip_locked=True)).all()
    for order in stale:
        release_deal(s, order, "Seller did not confirm availability in time. Ask re-opened.")
    return len(stale)
