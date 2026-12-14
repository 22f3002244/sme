import html
import logging
import os

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from email_service import send_transactional_email
from models import Order, OrderEvent
from models.database import SessionLocal


log = logging.getLogger("sortmyentries.notifications")


def send_order_update_emails(order_id, exclude_user_id=None) -> int:
    try:
        with SessionLocal() as db:
            order = db.get(Order, order_id)
            if order is None:
                log.error("Cannot send order notification: order %s does not exist.", order_id)
                return 0
            event = db.scalar(
                select(OrderEvent).where(OrderEvent.order_id == order.id)
                .order_by(OrderEvent.created_at.desc(), OrderEvent.id.desc()).limit(1)
            )
            if event is None:
                log.error("Cannot send order notification: order %s has no timeline event.", order_id)
                return 0
            recipients = [order.buyer, order.listing.seller]
            data = [
                (user.id, user.email, user.full_name)
                for user in recipients
                if user.notify_email and user.id != exclude_user_id
            ]
            event_message = event.message
            event_name = order.listing.event_name
    except SQLAlchemyError:
        log.exception("Could not load order %s for email notifications.", order_id)
        return 0

    site_url = (os.getenv("SITE_URL") or "").rstrip("/")
    order_url = f"{site_url}/order.html"
    subject = "SortMyEntries order update"
    for user_id, recipient, name in data:
        text_body = (
            f"Hi {name},\n\n"
            f"Update for your {event_name} order: {event_message}\n\n"
            f"Sign in to SortMyEntries to review your order: {order_url}\n"
        )
        html_body = (
            f"<p>Hi {html.escape(name)},</p>"
            f"<p>Update for your <strong>{html.escape(event_name)}</strong> order: "
            f"{html.escape(event_message)}</p>"
            f'<p><a href="{html.escape(order_url, quote=True)}">Sign in to review your order</a></p>'
        )
        if not send_transactional_email(recipient, subject, text_body, html_body):
            log.warning("Order notification delivery failed for user %s.", user_id)
    return len(data)
