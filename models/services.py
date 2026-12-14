"""Order flow. Call each inside a transaction:  with SessionLocal.begin() as s: create_order(s, ...)

Callers must take user ids from the signed-in session, never from the request body.
"""
from datetime import timedelta

from sqlalchemy import select

from models import (Dispute, DisputeStatus, Listing, ListingReview, ListingStatus, Order,
                    OrderEvent, OrderStatus, Payment, PaymentStatus, Payout, PayoutStatus,
                    Role, User, utcnow)

TRANSFER_WINDOW = timedelta(hours=2)
BUYER_PLATFORM_FEE_PERCENT = 5
SELLER_PLATFORM_FEE_PERCENT = 3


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


def review_listing(s, listing_id, admin_id, approve: bool, checks: dict[str, bool], reason=None):
    _admin(s, admin_id)
    listing = _lock(s, Listing, listing_id)
    _require(listing.status is ListingStatus.IN_REVIEW, "Listing is not in review")
    required = ("name_matches", "event_matches", "booking_ref_matches",
                "price_matches", "code_visible", "no_editing_signs")
    if approve:
        _require(all(checks.get(c) for c in required), "Every check must pass to approve")
        _require(listing.recordings, "No booking recording")
        _require(listing.seller.upi_id and listing.seller.cashfree_vendor_id,
                 "Seller payout setup is incomplete")
    else:
        _require(reason, "Give a rejection reason")
    s.add(ListingReview(listing_id=listing.id, admin_id=admin_id, approved=approve, reason=reason, **checks))
    listing.status = ListingStatus.LIVE if approve else ListingStatus.REJECTED


def create_order(s, listing_id, buyer_id, transfer_to: str) -> Order:
    listing = _lock(s, Listing, listing_id)  # stops two buyers racing
    _require(listing.status is ListingStatus.LIVE, "Ticket is no longer available")
    _require(listing.seller_id != buyer_id, "You cannot buy your own ticket")
    _require(listing.seller.upi_id and listing.seller.cashfree_vendor_id,
             "Seller payout setup is incomplete")
    subtotal = listing.unit_price_paise * listing.quantity
    buyer_fee = percentage_fee(subtotal, BUYER_PLATFORM_FEE_PERCENT)
    seller_fee = percentage_fee(subtotal, SELLER_PLATFORM_FEE_PERCENT)
    buyer_total = subtotal + buyer_fee
    _require(buyer_total <= 2**63 - 1, "Order total exceeds the supported range")
    order = Order(listing_id=listing.id, buyer_id=buyer_id, transfer_to=transfer_to,
                  subtotal_paise=subtotal, buyer_fee_paise=buyer_fee, seller_fee_paise=seller_fee,
                  buyer_fee_percent=BUYER_PLATFORM_FEE_PERCENT,
                  seller_fee_percent=SELLER_PLATFORM_FEE_PERCENT, total_paise=buyer_total)
    s.add(order)
    listing.status = ListingStatus.RESERVED
    s.flush()
    _log(s, order, "Order created. Waiting for payment.", buyer_id)
    return order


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
    _log(s, order, "Payment held. Request sent to seller.")


def mark_transferred(s, order_id, seller_id):
    order = _lock(s, Order, order_id)
    _require(order.listing.seller_id == seller_id, "Not your listing")
    _require(order.status is OrderStatus.AWAITING_TRANSFER, "Nothing to transfer")
    order.status, order.transferred_at = OrderStatus.AWAITING_CONFIRMATION, utcnow()
    _log(s, order, "Seller marked the ticket as transferred.", seller_id)


def _queue_payout(s, order):
    seller = order.listing.seller
    _require(seller.upi_id and seller.cashfree_vendor_id, "Seller payout setup is incomplete")
    order.status = OrderStatus.PAYOUT_PENDING
    s.add(Payout(order_id=order.id, seller_id=seller.id,
                 amount_paise=order.subtotal_paise - order.seller_fee_paise, upi_id=seller.upi_id))


def confirm_receipt(s, order_id, buyer_id):
    order = _lock(s, Order, order_id)
    _require(order.buyer_id == buyer_id, "Not your order")
    _require(order.status is OrderStatus.AWAITING_CONFIRMATION, "Nothing to confirm")
    order.confirmed_at = utcnow()
    _queue_payout(s, order)
    _log(s, order, "Buyer confirmed receipt. Payout sent to admin.", buyer_id)


def issue_payout(s, order_id, admin_id, utr: str):
    _admin(s, admin_id)
    order = _lock(s, Order, order_id)
    _require(order.status is OrderStatus.PAYOUT_PENDING, "No payout pending")
    payout = order.payout
    payout.status, payout.utr, payout.issued_by, payout.paid_at = PayoutStatus.PAID, utr, admin_id, utcnow()
    order.payment.status = PaymentStatus.RELEASED
    order.status, order.listing.status = OrderStatus.COMPLETED, ListingStatus.SOLD
    _log(s, order, f"Payment issued to seller. Ref {utr}", admin_id)


def open_dispute(s, order_id, buyer_id, reason: str):
    order = _lock(s, Order, order_id)
    _require(order.buyer_id == buyer_id, "Not your order")
    _require(order.status is OrderStatus.AWAITING_CONFIRMATION, "Cannot dispute now")
    order.status = OrderStatus.DISPUTED
    s.add(Dispute(order_id=order.id, reason=reason))
    _log(s, order, f"Buyer reported: {reason}", buyer_id)


def _refund(s, order, message, actor_id=None):
    order.status, order.listing.status = OrderStatus.REFUNDED, ListingStatus.REMOVED
    order.payment.status = PaymentStatus.REFUND_PENDING  # your worker calls the provider, then sets REFUNDED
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
    """Run every few minutes. Refunds orders the seller did not transfer in time."""
    overdue = s.scalars(select(Order).where(Order.status == OrderStatus.AWAITING_TRANSFER,
                                            Order.transfer_due_at < utcnow())
                        .with_for_update(skip_locked=True)).all()
    for order in overdue:
        _refund(s, order, "Seller did not transfer in time. Refund started.")
    return len(overdue)


def cancel_unpaid_orders(s, older_than=timedelta(minutes=10)) -> int:
    """Run every few minutes. Releases tickets held by abandoned checkouts.

    If a payment arrives after cancellation, payment_succeeded raises: refund it with the provider.
    """
    stale = s.scalars(select(Order).where(Order.status == OrderStatus.PENDING_PAYMENT,
                                          Order.created_at < utcnow() - older_than)
                      .with_for_update(skip_locked=True)).all()
    for order in stale:
        order.status, order.listing.status = OrderStatus.CANCELLED, ListingStatus.LIVE
        _log(s, order, "Payment not completed. Order cancelled.")
    return len(stale)
