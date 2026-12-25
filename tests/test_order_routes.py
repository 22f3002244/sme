import io
import os
import unittest
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from unittest.mock import patch

from cryptography.fernet import Fernet
from werkzeug.exceptions import BadRequest

os.environ.pop("DB_SECRET_ID", None)
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["DATA_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["APP_ENV"] = "test"
os.environ.pop("AWS_LAMBDA_FUNCTION_NAME", None)

import app as app_module
from app import app
from models import (
    AdminAuditLog,
    AskStatus,
    BuyerAsk,
    Category,
    DeliveryFormat,
    Dispute,
    DisputeStatus,
    Order,
    OrderStatus,
    OperationalEvent,
    Payment,
    PaymentStatus,
    Payout,
    PayoutStatus,
    ProofKind,
    ProofUploader,
    QuoteStatus,
    Role,
    SellerQuote,
    TransferProof,
    User,
    utcnow,
)
from models.database import SessionLocal, engine
from models.models import Base


class OrderRouteTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        app.config["SESSION_COOKIE_SECURE"] = False
        with SessionLocal.begin() as db:
            self.buyer = User(
                google_sub="route-buyer", email="route-buyer@test.com", full_name="Buyer",
                phone="9999999999",
            )
            self.seller = User(
                google_sub="route-seller", email="route-seller@test.com", full_name="Seller",
                phone="8888888888", upi_id="seller@upi", cashfree_vendor_id="vendor",
                seller_approved=True,
            )
            self.admin = User(
                google_sub="route-admin", email="route-admin@test.com", full_name="Admin",
                role=Role.ADMIN,
            )
            self.other = User(
                google_sub="route-other", email="route-other@test.com", full_name="Other"
            )
            db.add_all([self.buyer, self.seller, self.admin, self.other])
            db.flush()
            ask = BuyerAsk(
                buyer_id=self.buyer.id, event_name="Test Event", category=Category.CONCERTS,
                city="Mumbai", venue="Venue", event_at=utcnow() + timedelta(days=5),
                ticket_category="GA", quantity=1, budget_unit_paise=10000,
                status=AskStatus.LOCKED,
            )
            db.add(ask)
            db.flush()
            quote = SellerQuote(
                ask_id=ask.id, seller_id=self.seller.id, event_name=ask.event_name,
                ticket_type="GA", quantity=1, booking_platform="Test", booking_ref="REF",
                event_time=time(19, 30),
                delivery_format=DeliveryFormat.APP_TRANSFER, paid_unit_paise=10000,
                markup_percent=0, unit_price_paise=10000, verification_code="SM-1234",
                masking_confirmed=True, status=QuoteStatus.ACCEPTED,
            )
            db.add(quote)
            db.flush()
            order = Order(
                quote_id=quote.id, ask_id=ask.id, buyer_id=self.buyer.id,
                transfer_to=self.buyer.email, subtotal_paise=10000, delivery_fee_paise=0,
                buyer_fee_paise=500, seller_fee_paise=300, buyer_fee_percent=5,
                seller_fee_percent=3, total_paise=10500, status=OrderStatus.AWAITING_CONFIRMATION,
            )
            db.add(order)
            db.flush()
            db.add(TransferProof(
                order_id=order.id, storage_key="private/transfers/seller.png",
                uploaded_by=ProofUploader.SELLER, kind=ProofKind.IMAGE,
            ))
            self.buyer_id, self.seller_id = self.buyer.id, self.seller.id
            self.admin_id, self.other_id = self.admin.id, self.other.id
            self.order_id, self.ask_id, self.quote_id = order.id, ask.id, quote.id

    def tearDown(self):
        Base.metadata.drop_all(engine)
        engine.dispose()

    def login(self, client, user_id):
        with client.session_transaction() as session:
            session["user_id"] = user_id.hex
            session["_csrf"] = "test-token"

    def create_open_quote(self, seller_id=None):
        with SessionLocal.begin() as db:
            ask = BuyerAsk(
                buyer_id=self.buyer_id, event_name="Admin Test Event",
                category=Category.CONCERTS, city="Mumbai", venue="Venue",
                event_at=utcnow() + timedelta(days=5), ticket_category="GA",
                quantity=1, budget_unit_paise=10000, status=AskStatus.OPEN,
            )
            db.add(ask)
            db.flush()
            quote = SellerQuote(
                ask_id=ask.id, seller_id=seller_id or self.seller_id,
                event_name=ask.event_name, ticket_type="GA", quantity=1,
                booking_platform="Test", booking_ref="ADMIN-REF",
                event_time=time(19, 30), delivery_format=DeliveryFormat.APP_TRANSFER,
                paid_unit_paise=10000, markup_percent=0, unit_price_paise=10000,
                verification_code="SM-ADMIN", masking_confirmed=True,
                status=QuoteStatus.PENDING,
            )
            db.add(quote)
            db.flush()
            return ask.id, quote.id

    def admin_post(self, client, path, **data):
        return client.post(path, data={"_csrf": "test-token", **data})

    def test_admin_console_has_all_sections_and_rejects_non_admin(self):
        with SessionLocal.begin() as db:
            db.add(OperationalEvent(
                source="test_job", status="success", summary="Scheduled task completed."
            ))

        client = app.test_client()
        self.login(client, self.admin_id)
        response = client.get("/admin.html")
        self.assertEqual(response.status_code, 200)
        for section in (
            b"Recent orders", b"Users and seller access", b"Open asks",
            b"Seller payouts", b"Operations and job health",
            b"Administrative audit trail", b"Scheduled task completed.",
        ):
            self.assertIn(section, response.data)

        self.login(client, self.other_id)
        self.assertNotEqual(client.get("/admin.html").status_code, 200)

    def test_admin_closing_ask_requires_confirmation_and_audits_cascaded_quote(self):
        ask_id, quote_id = self.create_open_quote()
        client = app.test_client()
        self.login(client, self.admin_id)
        path = f"/admin/asks/{ask_id}/close"

        response = self.admin_post(client, path, reason="Policy violation")
        self.assertEqual(response.status_code, 400)
        with SessionLocal() as db:
            self.assertIs(db.get(BuyerAsk, ask_id).status, AskStatus.OPEN)

        response = self.admin_post(
            client, path, reason="Policy violation", confirm="on"
        )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            self.assertIs(db.get(BuyerAsk, ask_id).status, AskStatus.CANCELLED)
            quote = db.get(SellerQuote, quote_id)
            self.assertIs(quote.status, QuoteStatus.REJECTED)
            self.assertIn("Policy violation", quote.rejection_reason)
            audit = db.query(AdminAuditLog).one()
            self.assertEqual(audit.action, "ask_closed")
            self.assertEqual(audit.reason, "Policy violation")

    def test_admin_can_revoke_and_restore_seller_approval_with_audit(self):
        _, quote_id = self.create_open_quote()
        client = app.test_client()
        self.login(client, self.admin_id)
        path = f"/admin/users/{self.seller_id.hex}/seller-access"

        response = self.admin_post(
            client, path, action="revoke", reason="Verification expired", confirm="on"
        )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            seller = db.get(User, self.seller_id)
            self.assertFalse(seller.seller_approved)
            self.assertFalse(seller.is_verified_seller)
            self.assertIs(db.get(SellerQuote, quote_id).status, QuoteStatus.REJECTED)

        response = self.admin_post(
            client, path, action="approve", reason="Documents checked", confirm="on"
        )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            self.assertTrue(db.get(User, self.seller_id).is_verified_seller)
            self.assertEqual(
                {row.action for row in db.query(AdminAuditLog)},
                {"seller_approved", "seller_approval_revoked"},
            )

    def test_admin_suspension_closes_open_asks_and_restore_does_not_reapprove(self):
        with SessionLocal.begin() as db:
            ask = BuyerAsk(
                buyer_id=self.other_id, event_name="Other Ask",
                category=Category.CONCERTS, city="Mumbai", venue="Venue",
                event_at=utcnow() + timedelta(days=5), ticket_category="GA",
                quantity=1, budget_unit_paise=10000, status=AskStatus.OPEN,
            )
            db.add(ask)
            db.flush()
            ask_id = ask.id

        client = app.test_client()
        self.login(client, self.admin_id)
        path = f"/admin/users/{self.other_id.hex}/suspension"
        response = self.admin_post(
            client, path, action="suspend", reason="Abuse reports", confirm="on"
        )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            user = db.get(User, self.other_id)
            self.assertTrue(user.is_suspended)
            self.assertFalse(user.seller_approved)
            self.assertIs(db.get(BuyerAsk, ask_id).status, AskStatus.CANCELLED)

        response = self.admin_post(
            client, path, action="restore", reason="Appeal reviewed", confirm="on"
        )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            user = db.get(User, self.other_id)
            self.assertFalse(user.is_suspended)
            self.assertFalse(user.seller_approved)
            self.assertEqual(db.query(AdminAuditLog).count(), 2)

    def test_admin_cannot_suspend_a_user_with_an_active_order(self):
        client = app.test_client()
        self.login(client, self.admin_id)
        response = self.admin_post(
            client, f"/admin/users/{self.buyer_id.hex}/suspension",
            action="suspend", reason="Review needed", confirm="on",
        )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            self.assertFalse(db.get(User, self.buyer_id).is_suspended)
            self.assertEqual(db.query(AdminAuditLog).count(), 0)

    def test_admin_cancels_only_unpaid_orders_and_reopens_ask(self):
        with SessionLocal.begin() as db:
            order = db.get(Order, self.order_id)
            order.status = OrderStatus.AWAITING_AVAILABILITY

        client = app.test_client()
        self.login(client, self.admin_id)
        with patch("app.send_order_update_emails"):
            response = self.admin_post(
                client, f"/admin/orders/{self.order_id.hex}/cancel",
                reason="Seller unresponsive", confirm="on",
            )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            order = db.get(Order, self.order_id)
            self.assertIs(order.status, OrderStatus.CANCELLED)
            self.assertIs(order.quote.status, QuoteStatus.REJECTED)
            self.assertIs(order.ask.status, AskStatus.OPEN)
            self.assertEqual(db.query(AdminAuditLog).one().action, "order_cancelled")

    def test_admin_refund_queues_only_held_payment_and_audits_reason(self):
        with SessionLocal.begin() as db:
            order = db.get(Order, self.order_id)
            db.add(Payment(
                order_id=order.id, provider="cashfree", provider_payment_id="admin-refund",
                amount_paise=order.total_paise, method="upi", status=PaymentStatus.HELD,
            ))

        client = app.test_client()
        self.login(client, self.admin_id)
        with patch("app.send_order_update_emails"):
            response = self.admin_post(
                client, f"/admin/orders/{self.order_id.hex}/refund",
                reason="Evidence supports buyer", confirm="on",
            )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            order = db.get(Order, self.order_id)
            self.assertIs(order.status, OrderStatus.REFUNDED)
            self.assertIs(order.payment.status, PaymentStatus.REFUND_PENDING)
            self.assertIs(order.ask.status, AskStatus.OPEN)
            audit = db.query(AdminAuditLog).one()
            self.assertEqual(audit.action, "buyer_refund_queued")
            self.assertEqual(audit.reason, "Evidence supports buyer")

    def test_admin_dispute_resolution_requires_valid_confirmed_decision(self):
        with SessionLocal.begin() as db:
            order = db.get(Order, self.order_id)
            db.add(Payment(
                order_id=order.id, provider="cashfree", provider_payment_id="admin-dispute",
                amount_paise=order.total_paise, method="upi", status=PaymentStatus.HELD,
            ))
            dispute = Dispute(order_id=order.id, reason="Ticket rejected at entry")
            db.add(dispute)
            db.flush()
            dispute_id = dispute.id

        client = app.test_client()
        self.login(client, self.admin_id)
        path = f"/admin/disputes/{dispute_id.hex}/resolve"
        for decision, confirm in (("unknown", "on"), ("refund", None)):
            data = {"decision": decision, "note": "Evidence reviewed"}
            if confirm:
                data["confirm"] = confirm
            self.assertEqual(self.admin_post(client, path, **data).status_code, 400)

        with patch("app.send_order_update_emails"):
            response = self.admin_post(
                client, path, decision="refund", note="Evidence reviewed", confirm="on"
            )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            order = db.get(Order, self.order_id)
            dispute = db.get(Dispute, dispute_id)
            self.assertIs(dispute.status, DisputeStatus.REFUND_BUYER)
            self.assertIs(order.payment.status, PaymentStatus.REFUND_PENDING)
            self.assertEqual(db.query(AdminAuditLog).one().action, "dispute_refunded")

    def test_admin_payout_requires_confirmation_and_actual_settlement_reference(self):
        with SessionLocal.begin() as db:
            order = db.get(Order, self.order_id)
            order.status = OrderStatus.PAYOUT_PENDING
            db.add(Payment(
                order_id=order.id, provider="cashfree", provider_payment_id="admin-payout",
                amount_paise=order.total_paise, method="upi", status=PaymentStatus.HELD,
            ))
            db.add(Payout(
                order_id=order.id, seller_id=self.seller_id,
                amount_paise=order.subtotal_paise - order.seller_fee_paise,
                upi_id="seller@upi", status=PayoutStatus.PENDING,
            ))

        client = app.test_client()
        self.login(client, self.admin_id)
        release_path = f"/admin/orders/{self.order_id.hex}/release"
        self.assertEqual(self.admin_post(
            client, release_path, reason="Approved",
        ).status_code, 400)

        gateway = SimpleNamespace(
            split_after_payment=lambda *args: None,
            make_eligible_now=lambda *args: None,
        )
        with patch("app.payment_gateway", return_value=gateway), \
                patch("app.send_order_update_emails"):
            response = self.admin_post(
                client, release_path, reason="Approved", confirm="on"
            )
        self.assertEqual(response.status_code, 302)

        with patch("app.send_order_update_emails"):
            response = self.admin_post(
                client, f"/admin/orders/{self.order_id.hex}/paid",
                utr="UTR123456", reason="Cashfree confirms settlement", confirm="on",
            )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            order = db.get(Order, self.order_id)
            self.assertIs(order.status, OrderStatus.COMPLETED)
            self.assertIs(order.payment.status, PaymentStatus.RELEASED)
            self.assertIs(order.payout.status, PayoutStatus.PAID)
            self.assertEqual(db.query(AdminAuditLog).count(), 2)

    def test_dispute_requires_signature_valid_video_and_image_and_stores_buyer_proofs(self):
        client = app.test_client()
        self.login(client, self.buyer_id)
        data = {
            "_csrf": "test-token",
            "reason": "The ticket was rejected at entry.",
            "entry_video": (io.BytesIO(b"\x00\x00\x00\x18ftypisomvideo"), "gate.mp4"),
            "entry_photo": (io.BytesIO(b"\x89PNG\r\n\x1a\nphoto"), "ticket.png"),
        }
        with patch("app.put_private_object") as store, patch("app.send_order_update_emails"):
            response = client.post(
                f"/orders/{self.order_id}/dispute",
                data=data,
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(store.call_count, 2)
        with SessionLocal() as db:
            order = db.get(Order, self.order_id)
            proofs = db.query(TransferProof).filter_by(
                order_id=self.order_id, uploaded_by=ProofUploader.BUYER
            ).all()
            self.assertIs(order.status, OrderStatus.DISPUTED)
            self.assertEqual(db.query(Dispute).filter_by(order_id=self.order_id).count(), 1)
            self.assertEqual(
                {(proof.uploaded_by, proof.kind) for proof in proofs},
                {
                    (ProofUploader.BUYER, ProofKind.VIDEO),
                    (ProofUploader.BUYER, ProofKind.IMAGE),
                },
            )

        self.login(client, self.admin_id)
        response = client.get("/admin.html")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"View seller evidence", response.data)
        with SessionLocal() as db:
            buyer_video = db.query(TransferProof).filter_by(
                order_id=self.order_id, uploaded_by=ProofUploader.BUYER,
                kind=ProofKind.VIDEO,
            ).one()
            buyer_photo = db.query(TransferProof).filter_by(
                order_id=self.order_id, uploaded_by=ProofUploader.BUYER,
                kind=ProofKind.IMAGE,
            ).one()
        self.assertIn(
            f"/orders/{self.order_id}/proofs/{buyer_video.id}".encode(), response.data
        )
        self.assertIn(
            f"/orders/{self.order_id}/proofs/{buyer_photo.id}".encode(), response.data
        )

        self.login(client, self.other_id)
        with patch("app.get_private_object", return_value=b"image"):
            response = client.get(
                f"/orders/{self.order_id}/proofs/{buyer_photo.id}"
            )
        self.assertEqual(response.status_code, 403)
    def test_dispute_rejects_forged_file_type_and_non_buyer(self):
        client = app.test_client()
        self.login(client, self.buyer_id)
        data = {
            "_csrf": "test-token",
            "reason": "The ticket was rejected at entry.",
            "entry_video": (io.BytesIO(b"%PDF-1.7 not a video"), "gate.mp4"),
            "entry_photo": (io.BytesIO(b"\x89PNG\r\n\x1a\nphoto"), "ticket.png"),
        }
        with patch("app.put_private_object") as store:
            response = client.post(
                f"/orders/{self.order_id}/dispute",
                data=data,
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 400)
        store.assert_not_called()

        self.login(client, self.seller_id)
        with patch("app.put_private_object") as store:
            response = client.post(
                f"/orders/{self.order_id}/dispute",
                data={
                    "_csrf": "test-token",
                    "reason": "Not the buyer.",
                    "entry_video": (io.BytesIO(b"\x00\x00\x00\x18ftypisomvideo"), "gate.mp4"),
                    "entry_photo": (io.BytesIO(b"\x89PNG\r\n\x1a\nphoto"), "ticket.png"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 403)
        store.assert_not_called()

    def test_dispute_upload_limits_are_enforced_per_file(self):
        class OversizedStream:
            def __init__(self, signature):
                self.signature = signature

            def read(self, size):
                return self.signature + bytes(size - len(self.signature))

        self.assertEqual(app.config["MAX_CONTENT_LENGTH"], 65 * 1024 * 1024)
        for limit, kind, signature in (
            (50 * 1024 * 1024, ProofKind.VIDEO, b"\x00\x00\x00\x18ftypisom"),
            (10 * 1024 * 1024, ProofKind.IMAGE, b"\x89PNG\r\n\x1a\n"),
        ):
            with self.subTest(kind=kind.value), self.assertRaises(BadRequest):
                app_module.read_proof_upload(
                    SimpleNamespace(stream=OversizedStream(signature)),
                    limit,
                    kind,
                )

    def test_successful_payment_after_cancellation_is_queued_for_refund(self):
        with SessionLocal.begin() as db:
            order = db.get(Order, self.order_id)
            order.status = OrderStatus.CANCELLED
            order.quote.status = QuoteStatus.REJECTED
            order.ask.status = AskStatus.OPEN

        client = app.test_client()
        payment_gateway = type("Gateway", (), {"verify_webhook": lambda *args: True})()
        payload = {
            "type": "PAYMENT_SUCCESS_WEBHOOK",
            "data": {
                "order": {"order_id": self.order_id.hex},
                "payment": {
                    "cf_payment_id": "late-payment",
                    "payment_amount": "105.00",
                    "payment_group": "upi",
                },
            },
        }
        with patch("app.payment_gateway", return_value=payment_gateway), \
                patch("app.send_order_update_emails"):
            response = client.post("/webhooks/cashfree", json=payload)

        self.assertEqual(response.status_code, 200)
        with SessionLocal() as db:
            order = db.get(Order, self.order_id)
            self.assertIs(order.status, OrderStatus.CANCELLED)
            self.assertIs(order.ask.status, AskStatus.OPEN)
            self.assertIs(order.payment.status, PaymentStatus.REFUND_PENDING)
            self.assertEqual(order.payment.provider_payment_id, "late-payment")

    def test_seller_availability_then_buyer_payment_creates_checkout(self):
        with SessionLocal.begin() as db:
            db.get(Order, self.order_id).status = OrderStatus.AWAITING_AVAILABILITY

        client = app.test_client()
        self.login(client, self.seller_id)
        with patch("app.send_order_update_emails"):
            response = client.post(
                f"/orders/{self.order_id}/availability",
                data={"_csrf": "test-token", "available": "yes"},
            )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            self.assertIs(db.get(Order, self.order_id).status, OrderStatus.PENDING_PAYMENT)
            self.assertIsNone(db.get(Order, self.order_id).payment)

        gateway = type("Gateway", (), {
            "create_order": lambda *args: {"payment_session_id": "session-test"},
        })()
        self.login(client, self.buyer_id)
        with patch("app.payment_gateway", return_value=gateway) as gateway_factory:
            response = client.post(
                f"/orders/{self.order_id}/pay", data={"_csrf": "test-token"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"session-test", response.data)
        gateway_factory.assert_called_once()

    def test_buyer_cancel_reopens_quotes_page_and_keeps_alternative_pending(self):
        with SessionLocal.begin() as db:
            alternative = SellerQuote(
                ask_id=self.ask_id, seller_id=self.seller_id, event_name="Test Event",
                ticket_type="GA", quantity=1, booking_platform="Test", booking_ref="ALT-REF",
                delivery_format=DeliveryFormat.APP_TRANSFER, paid_unit_paise=10000,
                markup_percent=0, unit_price_paise=10000, verification_code="SM-5678",
                masking_confirmed=True, status=QuoteStatus.PENDING,
            )
            db.add(alternative)
            db.flush()
            db.get(Order, self.order_id).status = OrderStatus.AWAITING_AVAILABILITY
            alternative_id = alternative.id

        client = app.test_client()
        self.login(client, self.buyer_id)
        with patch("app.send_order_update_emails"):
            response = client.post(
                f"/orders/{self.order_id}/cancel",
                data={"_csrf": "test-token", "next": "quotes"},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, f"/ask/{self.ask_id}")
        with SessionLocal() as db:
            order = db.get(Order, self.order_id)
            self.assertIs(order.status, OrderStatus.CANCELLED)
            self.assertIs(order.ask.status, AskStatus.OPEN)
            self.assertIs(order.quote.status, QuoteStatus.REJECTED)
            self.assertIs(db.get(SellerQuote, alternative_id).status, QuoteStatus.PENDING)

    def test_ask_form_accepts_other_city_and_sport_category(self):
        client = app.test_client()
        self.login(client, self.buyer_id)
        form_page = client.get("/ask.html")
        self.assertEqual(form_page.status_code, 200)
        self.assertIn(b'value="sport"', form_page.data)
        self.assertIn(b'value="__other__">Other', form_page.data)
        self.assertNotIn(b'name="event_time"', form_page.data)

        event_date = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
        response = client.post(
            "/ask.html",
            data={
                "_csrf": "test-token",
                "event_name": "Local sports final",
                "category": "sport",
                "event_date": event_date,
                "city": "__other__",
                "other_city": "Lonavala",
                "venue": "Town ground",
                "ticket_category": "General",
                "quantity": "1",
                "budget_unit_rupees": "1500",
            },
        )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            ask = db.query(BuyerAsk).filter_by(event_name="Local sports final").one()
            self.assertEqual(ask.city, "Lonavala")
            self.assertEqual(ask.category.value, "sport")

    def test_seller_quote_form_collects_event_time_and_requires_it(self):
        with SessionLocal.begin() as db:
            db.get(BuyerAsk, self.ask_id).status = AskStatus.OPEN

        client = app.test_client()
        self.login(client, self.seller_id)
        response = client.get(f"/ask/{self.ask_id}/quote")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'name="event_time" type="time" required', response.data)

        response = client.post(
            f"/ask/{self.ask_id}/quote",
            data={"_csrf": "test-token"},
        )
        self.assertEqual(response.status_code, 400)

        with patch("app.put_private_object"):
            response = client.post(
                f"/ask/{self.ask_id}/quote",
                data={
                    "_csrf": "test-token",
                    "event_time": "19:30",
                    "ticket_type": "GA",
                    "quantity": "1",
                    "booking_platform": "Test",
                    "booking_ref": "SELLER-TIME-REF",
                    "delivery_format": "app",
                    "markup_percent": "0",
                    "paid_unit_rupees": "100",
                    "verification_code": "SM-2345",
                    "masking_confirmed": "on",
                    "proof": (io.BytesIO(b"video"), "proof.mp4"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        with SessionLocal() as db:
            quote = db.query(SellerQuote).filter_by(
                booking_ref="SELLER-TIME-REF"
            ).one()
            self.assertEqual(quote.event_time, time(19, 30))

    def test_ask_and_quote_expose_date_and_seller_time_separately(self):
        with SessionLocal() as db:
            ask = db.get(BuyerAsk, self.ask_id)
            quote = db.get(SellerQuote, self.quote_id)
            ask_data = app_module.public_ask(ask)
            quote_data = app_module.public_quote(quote)
        self.assertEqual(ask_data["date_display"], ask.event_at.strftime("%d %b %Y"))
        self.assertNotIn(",", ask_data["date_display"])
        self.assertIn("07:30 PM", quote_data["date_display"])

    def test_homepage_explains_quote_time_and_availability_before_payment(self):
        response = app.test_client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"event time", response.data)
        self.assertIn(b"locking the ask", response.data)
        self.assertIn(b"Buyer pays only after confirmation", response.data)
        self.assertIn(b"ask reopens", response.data)

    def test_other_city_requires_a_valid_custom_city(self):
        client = app.test_client()
        self.login(client, self.buyer_id)
        event_date = (utcnow() + timedelta(days=5)).astimezone(
            ZoneInfo("Asia/Kolkata")
        ).strftime("%Y-%m-%d")
        response = client.post(
            "/ask.html",
            data={
                "_csrf": "test-token",
                "event_name": "City validation event",
                "category": "sport",
                "event_date": event_date,
                "city": "__other__",
                "other_city": "",
                "venue": "Town ground",
                "ticket_category": "General",
                "quantity": "1",
                "budget_unit_rupees": "1500",
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_ask_allows_venue_to_be_omitted(self):
        client = app.test_client()
        self.login(client, self.buyer_id)
        form_page = client.get("/ask.html")
        self.assertIn(b'name="venue"', form_page.data)
        self.assertIn(b'Venue (optional)', form_page.data)
        self.assertNotIn(b'name="venue" maxlength="200" required', form_page.data)

        event_date = (utcnow() + timedelta(days=5)).astimezone(
            ZoneInfo("Asia/Kolkata")
        ).strftime("%Y-%m-%d")
        response = client.post(
            "/ask.html",
            data={
                "_csrf": "test-token",
                "event_name": "Venue optional event",
                "category": "sport",
                "event_date": event_date,
                "city": "Mumbai",
                "ticket_category": "General",
                "quantity": "1",
                "budget_unit_rupees": "1500",
            },
        )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            ask = db.query(BuyerAsk).filter_by(event_name="Venue optional event").one()
            self.assertEqual(ask.venue, "")

    def test_ask_rejects_comma_separated_ticket_categories(self):
        client = app.test_client()
        self.login(client, self.buyer_id)
        form_page = client.get("/ask.html")
        self.assertIn(b'pattern="[^,]+"', form_page.data)

        event_date = (utcnow() + timedelta(days=5)).astimezone(
            ZoneInfo("Asia/Kolkata")
        ).strftime("%Y-%m-%d")
        response = client.post(
            "/ask.html",
            data={
                "_csrf": "test-token",
                "event_name": "Single category event",
                "category": "sport",
                "event_date": event_date,
                "city": "Mumbai",
                "venue": "Town ground",
                "ticket_category": "General, VIP",
                "quantity": "4",
                "budget_unit_rupees": "1500",
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_account_profile_can_save_a_city_outside_the_list(self):
        client = app.test_client()
        self.login(client, self.buyer_id)
        response = client.get("/account.html")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'value="__other__">Other', response.data)

        response = client.post(
            "/account.html",
            data={
                "_csrf": "test-token",
                "full_name": "Buyer",
                "phone": "",
                "city": "__other__",
                "other_city": "Lonavala",
                "upi_id": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        with SessionLocal() as db:
            self.assertEqual(db.get(User, self.buyer_id).city, "Lonavala")


if __name__ == "__main__":
    unittest.main()
