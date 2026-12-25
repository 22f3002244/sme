"""Reverse-marketplace order flow. Call each inside a transaction:
    with SessionLocal.begin() as s: accept_quote(s, ...)

Callers must take user ids from the signed-in session, never from the request body.
"""
import os
from datetime import timedelta

from sqlalchemy import select

from models import (
    AskStatus,
    BuyerAsk,
    DeliveryFormat,
    Dispute,
    DisputeStatus,
    MAX_MARKUP_PERCENT,
    Order,
    OrderEvent,
    OrderStatus,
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


def create_ask(s, buyer_id, event_name: str, category, city: str, venue: str,
               event_at, ticket_category: str, quantity: int, budget_unit_paise: int) -> BuyerAsk:
    _require(1 <= quantity <= 6, "Quantity must be between 1 and 6")
    _require(budget_unit_paise > 0, "Budget per ticket must be positive")
    _require(event_at > utcnow(), "Event date must be in the future")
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
    ask = _lock(s, BuyerAsk, ask_id)
    _require(ask.buyer_id == buyer_id, "Not your ask")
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
                 masking_confirmed: bool, quote_id=None) -> SellerQuote:
    ask = _lock(s, BuyerAsk, ask_id)
    _require(ask.status is AskStatus.OPEN, "This ask is no longer accepting quotes")
    _require(ask.buyer_id != seller_id, "You cannot quote on your own ask")
    seller = s.get(User, seller_id)
    _require(seller and seller.is_verified_seller,
             "Complete phone, UPI, and Cashfree seller verification before quoting")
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
    quote = _lock(s, SellerQuote, quote_id)
    ask = _lock(s, BuyerAsk, quote.ask_id)
    _require(ask.buyer_id == buyer_id, "Only the buyer can reject quotes on this ask")
    _require(quote.status is QuoteStatus.PENDING, "Quote is not pending")
    quote.status = QuoteStatus.REJECTED
    quote.rejection_reason = (reason or "").strip()[:1000] or None


def accept_quote(s, quote_id, buyer_id, transfer_to: str, delivery_address: str | None = None) -> Order:
    quote = _lock(s, SellerQuote, quote_id)
    ask = _lock(s, BuyerAsk, quote.ask_id)
    _require(ask.buyer_id == buyer_id, "Only the buyer who posted this ask can accept a quote")
    _require(ask.status is AskStatus.OPEN, "This ask is already locked or closed")
    _require(quote.status is QuoteStatus.PENDING, "This quote is no longer available")
    _require(quote.seller_id != buyer_id, "You cannot buy your own ticket")
    _require(quote.seller.is_verified_seller, "Seller verification / payout setup is incomplete")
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
    _require(seller.is_verified_seller, "Seller payout setup is incomplete")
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


def issue_payout(s, order_id, admin_id, utr: str):
    _admin(s, admin_id)
    order = _lock(s, Order, order_id)
    _require(order.status is OrderStatus.PAYOUT_PENDING, "No payout pending")
    payout = order.payout
    payout.status, payout.utr, payout.issued_by, payout.paid_at = PayoutStatus.PAID, utr, admin_id, utcnow()
    order.payment.status = PaymentStatus.RELEASED
    order.status, order.quote.status = OrderStatus.COMPLETED, QuoteStatus.SOLD
    order.ask.status = AskStatus.FULFILLED
    _log(s, order, f"Payment issued to seller. Ref {utr}", admin_id)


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
