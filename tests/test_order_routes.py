import io
import os
import unittest
from datetime import timedelta
from types import SimpleNamespace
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
    AskStatus,
    BuyerAsk,
    Category,
    DeliveryFormat,
    Dispute,
    Order,
    OrderStatus,
    Payment,
    PaymentStatus,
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


if __name__ == "__main__":
    unittest.main()
