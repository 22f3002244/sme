
import logging
from datetime import timedelta

import httpx
from sqlalchemy import select
from botocore.exceptions import BotoCoreError

from models import (
    Dispute,
    DisputeStatus,
    Order,
    OrderStatus,
    Payment,
    PaymentStatus,
    ProofRecording,
    utcnow,
    services,
)
from models.database import SessionLocal
from notifications import send_order_update_emails
from payment.client import Cashfree, CashfreeError
from storage import delete_private_object


log = logging.getLogger("sortmyentries.background_jobs")


def process_payment_jobs():
    try:
        processed_refunds, failed_refunds, refund_count = _process_payment_jobs()
    except Exception:
        with SessionLocal.begin() as db:
            services.record_operational_event(
                db, "payment_reconciliation", "failed",
                "Payment reconciliation failed; see application logs.",
            )
        raise
    status = "partial_failure" if failed_refunds else "success"
    with SessionLocal.begin() as db:
        services.record_operational_event(
            db, "payment_reconciliation", status,
            f"{processed_refunds} refunds completed; {failed_refunds} failed attempts; "
            f"{refund_count} pending refunds checked.",
        )
    return processed_refunds


def _process_payment_jobs():
    gateway = Cashfree()
    now = utcnow()
    notification_order_ids = set()

    with SessionLocal.begin() as db:
        unconfirmed_ids = db.scalars(
            select(Order.id).where(
                Order.status == OrderStatus.AWAITING_AVAILABILITY,
                Order.created_at < now - timedelta(minutes=30),
            ).with_for_update(skip_locked=True)
        ).all()

        stale_ids = db.scalars(
            select(Order.id).where(
                Order.status == OrderStatus.PENDING_PAYMENT,
                Order.created_at < now - timedelta(minutes=30),
            ).with_for_update(skip_locked=True)
        ).all()

        overdue_ids = db.scalars(
            select(Order.id).where(
                Order.status == OrderStatus.AWAITING_TRANSFER,
                Order.transfer_due_at < now,
            ).with_for_update(skip_locked=True)
        ).all()

        services.cancel_unconfirmed_orders(db, timedelta(minutes=30))
        services.cancel_unpaid_orders(db, timedelta(minutes=30))
        services.refund_overdue_transfers(db)

        payment_ids = db.scalars(
            select(Payment.id).where(
                Payment.status == PaymentStatus.REFUND_PENDING
            )
        ).all()

        notification_order_ids.update(stale_ids)
        notification_order_ids.update(unconfirmed_ids)
        notification_order_ids.update(overdue_ids)

    for order_id in notification_order_ids:
        send_order_update_emails(order_id)

    processed_refunds = 0
    failed_refunds = 0

    for payment_id in payment_ids:
        try:
            notification_order_id = None

            with SessionLocal.begin() as db:
                payment = db.get(Payment, payment_id, with_for_update=True)

                if payment and payment.status is PaymentStatus.REFUND_PENDING:
                    result = gateway.refund(
                        payment.order_id.hex,
                        f"rf_{payment.id.hex}",
                        payment.amount_paise,
                    )

                    if result.get("refund_status") == "SUCCESS":
                        payment.status = PaymentStatus.REFUNDED

                        if payment.order.status is OrderStatus.CANCELLED:
                            payment.order.status = OrderStatus.REFUNDED

                        notification_order_id = payment.order_id

                        db.add(
                            services.OrderEvent(
                                order_id=payment.order_id,
                                message="Cashfree refund completed.",
                            )
                        )

            if notification_order_id:
                processed_refunds += 1
                send_order_update_emails(notification_order_id)

        except (CashfreeError, httpx.HTTPError, ValueError):
            failed_refunds += 1
            log.exception("Cashfree refund failed for %s", payment_id)

    return processed_refunds, failed_refunds, len(payment_ids)

def purge_expired_recordings(db, now):
    expired_proofs = db.scalars(
        select(ProofRecording)
        .where(
            ProofRecording.purge_after.is_not(None),
            ProofRecording.purge_after <= now,
            ProofRecording.purged_at.is_(None),
        )
        .with_for_update(skip_locked=True)
    ).all()

    purged = 0

    for proof in expired_proofs:
        has_open_dispute = db.scalar(
            select(Dispute.id)
            .join(Order)
            .where(
                Order.quote_id == proof.quote_id,
                Dispute.status == DisputeStatus.OPEN,
            )
            .limit(1)
        )

        if has_open_dispute:
            continue

        try:
            delete_private_object(proof.storage_key)
        except (OSError, ValueError, BotoCoreError, RuntimeError):
            log.exception(
                "Could not purge expired proof recording %s",
                proof.id,
            )
            continue

        proof.purged_at = now
        purged += 1

    return purged
