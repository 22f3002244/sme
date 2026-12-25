"""End-to-end tests for the 7-step reverse marketplace flow."""
import os
import unittest
from datetime import datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet

os.environ.pop("DB_SECRET_ID", None)
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["DATA_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["APP_ENV"] = "test"
os.environ.pop("AWS_LAMBDA_FUNCTION_NAME", None)

from models import (
    AskStatus,
    Category,
    DeliveryFormat,
    Dispute,
    OrderStatus,
    PaymentStatus,
    PayoutStatus,
    ProofRecording,
    QuoteStatus,
    Role,
    User,
    services,
    utcnow,
)
from models.database import SessionLocal, engine
from models.models import Base


class ReverseFlowTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.event_at = utcnow() + timedelta(days=10)
        with SessionLocal.begin() as db:
            self.buyer = User(google_sub="b1", email="buyer@test.com", full_name="Buyer One",
                              phone="9999999999")
            self.seller1 = User(google_sub="s1", email="seller1@test.com", full_name="Seller One",
                                phone="8888888888", upi_id="s1@upi", cashfree_vendor_id="v_s1",
                                seller_approved=True)
            self.seller2 = User(google_sub="s2", email="seller2@test.com", full_name="Seller Two",
                                phone="7777777777", upi_id="s2@upi", cashfree_vendor_id="v_s2",
                                seller_approved=True)
            self.unverified = User(google_sub="u1", email="unverified@test.com", full_name="Unverified")
            self.admin = User(google_sub="a1", email="admin@test.com", full_name="Admin",
                              role=Role.ADMIN)
            db.add_all([self.buyer, self.seller1, self.seller2, self.unverified, self.admin])
            db.flush()
            self.buyer_id = self.buyer.id
            self.seller1_id = self.seller1.id
            self.seller2_id = self.seller2.id
            self.unverified_id = self.unverified.id
            self.admin_id = self.admin.id

    def tearDown(self):
        Base.metadata.drop_all(engine)
        engine.dispose()

    def test_anti_scalping_and_verification_guards(self):
        with SessionLocal.begin() as db:
            ask = services.create_ask(
                db, self.buyer_id, "Coldplay", Category.CONCERTS, "Mumbai", "DY Patil",
                self.event_at, "GA", 4, 300000,
            )
            ask_id = ask.id

        # Unverified seller cannot quote
        with self.assertRaises(services.FlowError):
            with SessionLocal.begin() as db:
                services.submit_quote(
                    db, ask_id, self.unverified_id, "GA", 4, "BookMyShow", "BMS1",
                    DeliveryFormat.APP_TRANSFER, 300000, 5, "SM-1001", True, time(19, 30),
                )

        # Must confirm masking of QR, barcode, booking ID, name, phone, email
        with self.assertRaises(services.FlowError):
            with SessionLocal.begin() as db:
                services.submit_quote(
                    db, ask_id, self.seller1_id, "GA", 4, "BookMyShow", "BMS1",
                    DeliveryFormat.APP_TRANSFER, 300000, 5, "SM-1001", False, time(19, 30),
                )

        # Markup > 10% (inflated resale) is blocked
        with self.assertRaises(services.FlowError):
            with SessionLocal.begin() as db:
                services.submit_quote(
                    db, ask_id, self.seller1_id, "GA", 4, "BookMyShow", "BMS1",
                    DeliveryFormat.APP_TRANSFER, 300000, 25, "SM-1001", True, time(19, 30),
                )

    def test_ask_service_allows_a_blank_venue(self):
        with SessionLocal.begin() as db:
            ask = services.create_ask(
                db, self.buyer_id, "Coldplay", Category.CONCERTS, "Mumbai", "   ",
                self.event_at, "GA", 1, 300000,
            )
            self.assertEqual(ask.venue, "")

    def test_ask_service_rejects_multiple_ticket_categories(self):
        with self.assertRaises(services.FlowError):
            with SessionLocal.begin() as db:
                services.create_ask(
                    db, self.buyer_id, "Coldplay", Category.CONCERTS, "Mumbai", "DY Patil",
                    self.event_at, "GA, VIP", 4, 300000,
                )

    def test_quote_rejects_an_event_time_that_has_already_passed(self):
        with SessionLocal.begin() as db:
            ask = services.create_ask(
                db, self.buyer_id, "Coldplay", Category.CONCERTS, "Mumbai", "DY Patil",
                self.event_at, "GA", 1, 300000,
            )
            ask_id = ask.id
        event_date = self.event_at.astimezone(ZoneInfo("Asia/Kolkata")).date()
        now = datetime.combine(event_date, time(12), tzinfo=ZoneInfo("Asia/Kolkata"))
        with self.assertRaises(services.FlowError):
            with patch("models.services.utcnow", return_value=now):
                with SessionLocal.begin() as db:
                    services.submit_quote(
                        db, ask_id, self.seller1_id, "GA", 1, "BookMyShow", "BMS-PAST",
                        DeliveryFormat.APP_TRANSFER, 280000, 0, "SM-1005", True, time(11, 59),
                    )

    def test_full_7_step_digital_flow(self):
        # 1. Ask
        with SessionLocal.begin() as db:
            ask = services.create_ask(
                db, self.buyer_id, "Coldplay", Category.CONCERTS, "Mumbai", "DY Patil",
                self.event_at, "GA", 4, 300000,
            )
            ask_id = ask.id

        # 2 & 3. Two verified sellers submit quotes with masked proof
        with SessionLocal.begin() as db:
            q1 = services.submit_quote(
                db, ask_id, self.seller1_id, "GA", 4, "BookMyShow", "BMS1",
                DeliveryFormat.APP_TRANSFER, 280000, 5, "SM-1001", True, time(19, 30),
            )
            q2 = services.submit_quote(
                db, ask_id, self.seller2_id, "GA", 4, "District", "DST2",
                DeliveryFormat.APP_TRANSFER, 270000, 0, "SM-1002", True, time(19, 30),
            )
            self.assertEqual(q1.event_time, time(19, 30))
            db.add(ProofRecording(quote_id=q1.id, storage_key="proof/q1.webm",
                                  sha256="a" * 64, size_bytes=100))
            db.add(ProofRecording(quote_id=q2.id, storage_key="proof/q2.webm",
                                  sha256="b" * 64, size_bytes=100))
            q1_id, q2_id = q1.id, q2.id

        # 4. Buyer rejects q1, accepts & locks q2
        with SessionLocal.begin() as db:
            services.reject_quote(db, q1_id, self.buyer_id, "Too high")
            order = services.accept_quote(db, q2_id, self.buyer_id, "buyer@test.com")
            order_id = order.id
            self.assertEqual(order.delivery_fee_paise, 0)
            self.assertEqual(order.subtotal_paise, 270000 * 4)
            self.assertIs(order.status, OrderStatus.AWAITING_AVAILABILITY)

        # 5. Pay
        with SessionLocal.begin() as db:
            services.confirm_availability(db, order_id, self.seller2_id)
            order = db.get(services.Order, order_id)
            services.payment_succeeded(db, order_id, "cashfree", "cf_123", order.total_paise, "upi")

        # 6. Deliver (official transfer)
        with SessionLocal.begin() as db:
            services.mark_transferred(db, order_id, self.seller2_id)

        # 7. Confirm entry at venue -> payout queued -> admin pays
        with SessionLocal.begin() as db:
            services.confirm_receipt(db, order_id, self.buyer_id)
            order = db.get(services.Order, order_id)
            self.assertIs(order.status, OrderStatus.PAYOUT_PENDING)
            self.assertIs(order.ask.status, AskStatus.FULFILLED)
            services.issue_payout(db, order_id, self.admin_id, "UTR123456", "Verified payout.")
            self.assertIs(order.status, OrderStatus.COMPLETED)
            self.assertIs(order.payment.status, PaymentStatus.RELEASED)
            self.assertIs(order.payout.status, PayoutStatus.PAID)
            self.assertIs(order.quote.status, QuoteStatus.SOLD)

    def test_availability_rejection_reopens_ask_and_preserves_other_quotes(self):
        with SessionLocal.begin() as db:
            ask = services.create_ask(
                db, self.buyer_id, "Coldplay", Category.CONCERTS, "Mumbai", "DY Patil",
                self.event_at, "GA", 1, 300000,
            )
            first = services.submit_quote(
                db, ask.id, self.seller1_id, "GA", 1, "BookMyShow", "BMS-1",
                DeliveryFormat.APP_TRANSFER, 280000, 0, "SM-1001", True, time(19, 30),
            )
            alternative = services.submit_quote(
                db, ask.id, self.seller2_id, "GA", 1, "District", "DST-2",
                DeliveryFormat.APP_TRANSFER, 270000, 0, "SM-1002", True, time(19, 30),
            )
            db.add_all([
                ProofRecording(quote_id=first.id, storage_key="proof/first.webm",
                               sha256="d" * 64, size_bytes=100),
                ProofRecording(quote_id=alternative.id, storage_key="proof/alternative.webm",
                               sha256="e" * 64, size_bytes=100),
            ])
            order = services.accept_quote(db, first.id, self.buyer_id, "buyer@test.com")
            order_id, ask_id, alternative_id = order.id, ask.id, alternative.id

        with SessionLocal.begin() as db:
            order = db.get(services.Order, order_id)
            services.release_deal(db, order, "Ticket no longer available.")

        with SessionLocal() as db:
            order = db.get(services.Order, order_id)
            self.assertIs(order.status, OrderStatus.CANCELLED)
            self.assertIs(order.ask.status, AskStatus.OPEN)
            self.assertIs(order.quote.status, QuoteStatus.REJECTED)
            self.assertEqual(order.quote.rejection_reason, "Ticket no longer available.")
            self.assertIs(db.get(services.SellerQuote, alternative_id).status, QuoteStatus.PENDING)
            self.assertEqual(order.ask.id, ask_id)

    def test_seller_cannot_confirm_availability_for_another_quote(self):
        with SessionLocal.begin() as db:
            ask = services.create_ask(
                db, self.buyer_id, "Coldplay", Category.CONCERTS, "Mumbai", "DY Patil",
                self.event_at, "GA", 1, 300000,
            )
            quote = services.submit_quote(
                db, ask.id, self.seller1_id, "GA", 1, "BookMyShow", "BMS-3",
                DeliveryFormat.APP_TRANSFER, 280000, 0, "SM-1003", True, time(19, 30),
            )
            db.add(ProofRecording(quote_id=quote.id, storage_key="proof/third.webm",
                                  sha256="f" * 64, size_bytes=100))
            order = services.accept_quote(db, quote.id, self.buyer_id, "buyer@test.com")
            order_id = order.id

        with self.assertRaises(services.FlowError):
            with SessionLocal.begin() as db:
                services.confirm_availability(db, order_id, self.seller2_id)

        with SessionLocal() as db:
            self.assertIs(db.get(services.Order, order_id).status,
                          OrderStatus.AWAITING_AVAILABILITY)

    def test_dispute_refund_releases_held_payment(self):
        with SessionLocal.begin() as db:
            ask = services.create_ask(
                db, self.buyer_id, "Coldplay", Category.CONCERTS, "Mumbai", "DY Patil",
                self.event_at, "GA", 1, 300000,
            )
            quote = services.submit_quote(
                db, ask.id, self.seller1_id, "GA", 1, "BookMyShow", "BMS-4",
                DeliveryFormat.APP_TRANSFER, 280000, 0, "SM-1004", True, time(19, 30),
            )
            db.add(ProofRecording(quote_id=quote.id, storage_key="proof/fourth.webm",
                                  sha256="1" * 64, size_bytes=100))
            order = services.accept_quote(db, quote.id, self.buyer_id, "buyer@test.com")
            order_id = order.id

        with SessionLocal.begin() as db:
            services.confirm_availability(db, order_id, self.seller1_id)
            order = db.get(services.Order, order_id)
            services.payment_succeeded(
                db, order_id, "cashfree", "dispute-payment", order.total_paise, "upi"
            )
            services.mark_transferred(db, order_id, self.seller1_id)
            services.open_dispute(db, order_id, self.buyer_id, "Entry denied.")
            dispute_id = db.query(Dispute).filter_by(order_id=order_id).one().id
            services.resolve_dispute(db, dispute_id, self.admin_id, True, "Refund buyer.")

        with SessionLocal() as db:
            order = db.get(services.Order, order_id)
            self.assertIs(order.status, OrderStatus.REFUNDED)
            self.assertIs(order.payment.status, PaymentStatus.REFUND_PENDING)

    def test_physical_ticket_porter_delivery_flow(self):
        with SessionLocal.begin() as db:
            ask = services.create_ask(
                db, self.buyer_id, "Coldplay", Category.CONCERTS, "Mumbai", "DY Patil",
                self.event_at, "GA", 2, 300000,
            )
            q = services.submit_quote(
                db, ask.id, self.seller1_id, "GA Wristband", 2, "BookMyShow", "BMS99",
                DeliveryFormat.COURIER, 250000, 10, "SM-2002", True, time(19, 30),
            )
            db.add(ProofRecording(quote_id=q.id, storage_key="proof/porter.webm",
                                  sha256="c" * 64, size_bytes=100))
            q_id = q.id

        # Physical ticket requires delivery_address and charges Porter delivery fee
        with self.assertRaises(services.FlowError):
            with SessionLocal.begin() as db:
                services.accept_quote(db, q_id, self.buyer_id, "9999999999", delivery_address=None)

        with SessionLocal.begin() as db:
            order = services.accept_quote(
                db, q_id, self.buyer_id, "9999999999",
                delivery_address="Flat 402, Sea View, Bandra West, Mumbai",
            )
            order_id = order.id
            self.assertEqual(order.delivery_fee_paise, 15000)
            services.confirm_availability(db, order.id, self.seller1_id)
            services.payment_succeeded(db, order_id, "cashfree", "cf_456", order.total_paise, "upi")

        # Seller cannot mark digital transfer for a physical ticket
        with self.assertRaises(services.FlowError):
            with SessionLocal.begin() as db:
                services.mark_transferred(db, order_id, self.seller1_id)

        # Seller books Porter pickup through platform
        with SessionLocal.begin() as db:
            booking = services.book_porter_and_dispatch(
                db, order_id, self.seller1_id, "PRT-ABC123",
                "12 Hill Road, Bandra, Mumbai", "8888888888",
                tracking_url="https://porter.in/track/PRT-ABC123",
                estimated_fee_paise=15000,
            )
            self.assertEqual(booking.porter_order_id, "PRT-ABC123")
            order = db.get(services.Order, order_id)
            self.assertIs(order.status, OrderStatus.AWAITING_CONFIRMATION)

        # Buyer confirms entry at venue
        with SessionLocal.begin() as db:
            services.confirm_receipt(db, order_id, self.buyer_id)
            order = db.get(services.Order, order_id)
            self.assertIs(order.status, OrderStatus.PAYOUT_PENDING)
