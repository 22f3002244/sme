"""Local functional tests. All external effects are replaced with test doubles."""
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from cryptography.fernet import Fernet

# Keep this test process isolated from application environment configuration.
os.environ.pop("DB_SECRET_ID", None)
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["DATA_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ.pop("AWS_LAMBDA_FUNCTION_NAME", None)

from sqlalchemy import select

import background_jobs as jobs
from models import (AskStatus, BuyerAsk, Category, DeliveryFormat, Dispute, DisputeStatus,
                    Order, OrderStatus, Payment, PaymentStatus, ProofRecording,
                    QuoteStatus, SellerQuote, User, utcnow)
from models.database import SessionLocal, engine
from models.models import Base


class BackgroundJobsTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.now = utcnow()
        with SessionLocal.begin() as db:
            seller = User(google_sub="seller", email="seller@example.test", full_name="Seller",
                          phone="9876543210", upi_id="seller@upi", cashfree_vendor_id="s_test")
            buyer = User(google_sub="buyer", email="buyer@example.test", full_name="Buyer")
            db.add_all([seller, buyer])
            db.flush()
            ask = BuyerAsk(buyer_id=buyer.id, event_name="Test", category=Category.CONCERTS,
                           city="Mumbai", venue="Test", event_at=self.now + timedelta(days=5),
                           ticket_category="GA", quantity=1, budget_unit_paise=10000,
                           status=AskStatus.OPEN)
            db.add(ask)
            db.flush()
            self.ask_id = ask.id
            self.quote_ids = []
            for n in range(3):
                quote = SellerQuote(ask_id=ask.id, seller_id=seller.id, event_name="Test",
                                    ticket_type="GA", quantity=1, booking_platform="test",
                                    booking_ref=str(n), delivery_format=DeliveryFormat.APP_TRANSFER,
                                    paid_unit_paise=10000, markup_percent=0, unit_price_paise=10000,
                                    verification_code="SM-1234", masking_confirmed=True,
                                    status=QuoteStatus.PENDING)
                db.add(quote)
                db.flush()
                self.quote_ids.append(quote.id)
            for n, quote_id in enumerate(self.quote_ids):
                db.add(ProofRecording(quote_id=quote_id, storage_key=f"proof/{n}",
                                      sha256=f"{n:064x}", size_bytes=10,
                                      purge_after=self.now + timedelta(days=1 if n == 1 else -1)))
            order = Order(quote_id=self.quote_ids[2], ask_id=ask.id, buyer_id=buyer.id,
                          transfer_to="test@example.com", subtotal_paise=10000,
                          delivery_fee_paise=0, buyer_fee_paise=0, seller_fee_paise=0,
                          buyer_fee_percent=0, seller_fee_percent=0, total_paise=10000,
                          status=OrderStatus.DISPUTED)
            db.add(order)
            db.flush()
            db.add(Dispute(order_id=order.id, reason="Test", status=DisputeStatus.OPEN))

    def tearDown(self):
        Base.metadata.drop_all(engine)
        engine.dispose()

    def test_purge_only_expired_without_open_dispute(self):
        with patch.object(jobs, "delete_private_object") as delete:
            with SessionLocal.begin() as db:
                self.assertEqual(jobs.purge_expired_recordings(db, self.now), 1)
            delete.assert_called_once_with("proof/0")
            with SessionLocal.begin() as db:
                self.assertEqual(jobs.purge_expired_recordings(db, self.now), 0)
        with SessionLocal() as db:
            rows = db.scalars(select(ProofRecording).order_by(ProofRecording.storage_key)).all()
            self.assertEqual([r.purged_at is not None for r in rows], [True, False, False])

    def test_failed_delete_leaves_record_pending(self):
        with patch.object(jobs, "delete_private_object", side_effect=OSError("test failure")):
            with SessionLocal.begin() as db:
                self.assertEqual(jobs.purge_expired_recordings(db, self.now), 0)
        with SessionLocal() as db:
            self.assertTrue(all(r.purged_at is None for r in db.scalars(select(ProofRecording))))

    def add_pending_refund(self):
        with SessionLocal.begin() as db:
            buyer = db.scalar(select(User).where(User.google_sub == "buyer"))
            order = Order(quote_id=self.quote_ids[0], ask_id=self.ask_id, buyer_id=buyer.id,
                          transfer_to="test@example.com", subtotal_paise=10000,
                          delivery_fee_paise=0, buyer_fee_paise=0, seller_fee_paise=0,
                          buyer_fee_percent=0, seller_fee_percent=0, total_paise=10000,
                          status=OrderStatus.CANCELLED)
            db.add(order)
            db.flush()
            payment = Payment(order_id=order.id, provider="cashfree", provider_payment_id="test-pay",
                              amount_paise=10000, method="test", status=PaymentStatus.REFUND_PENDING)
            db.add(payment)
            db.flush()
            return payment.id, order.id

    def test_successful_refund_is_not_repeated(self):
        payment_id, order_id = self.add_pending_refund()
        with patch.object(jobs, "Cashfree") as gateway, patch.object(jobs, "send_order_update_emails"):
            gateway.return_value.refund.return_value = {"refund_status": "SUCCESS"}
            self.assertEqual(jobs.process_payment_jobs(), 1)
            self.assertEqual(jobs.process_payment_jobs(), 0)
            gateway.return_value.refund.assert_called_once_with(
                order_id.hex, f"rf_{payment_id.hex}", 10000)

    def test_failed_refund_remains_pending(self):
        payment_id, _ = self.add_pending_refund()
        with patch.object(jobs, "Cashfree") as gateway, patch.object(jobs, "send_order_update_emails"):
            gateway.return_value.refund.side_effect = jobs.CashfreeError(503, "test failure")
            self.assertEqual(jobs.process_payment_jobs(), 0)
        with SessionLocal() as db:
            self.assertIs(db.get(Payment, payment_id).status, PaymentStatus.REFUND_PENDING)

    def test_unconfirmed_availability_timeout_reopens_ask(self):
        with SessionLocal.begin() as db:
            ask = db.get(BuyerAsk, self.ask_id)
            quote = db.get(SellerQuote, self.quote_ids[0])
            ask.status = AskStatus.LOCKED
            quote.status = QuoteStatus.ACCEPTED
            order = Order(
                quote_id=quote.id, ask_id=ask.id, buyer_id=ask.buyer_id,
                transfer_to="buyer@example.test", subtotal_paise=10000,
                delivery_fee_paise=0, buyer_fee_paise=0, seller_fee_paise=0,
                buyer_fee_percent=0, seller_fee_percent=0, total_paise=10000,
                status=OrderStatus.AWAITING_AVAILABILITY,
                created_at=self.now - timedelta(minutes=31),
            )
            db.add(order)
            db.flush()
            order_id = order.id

        with patch.object(jobs, "Cashfree"), patch.object(jobs, "send_order_update_emails") as notify:
            self.assertEqual(jobs.process_payment_jobs(), 0)
            notify.assert_called_once_with(order_id)

        with SessionLocal() as db:
            order = db.get(Order, order_id)
            self.assertIs(order.status, OrderStatus.CANCELLED)
            self.assertIs(order.ask.status, AskStatus.OPEN)
            self.assertIs(order.quote.status, QuoteStatus.REJECTED)

    def test_unpaid_checkout_timeout_reopens_ask(self):
        with SessionLocal.begin() as db:
            ask = db.get(BuyerAsk, self.ask_id)
            quote = db.get(SellerQuote, self.quote_ids[1])
            ask.status = AskStatus.LOCKED
            quote.status = QuoteStatus.ACCEPTED
            order = Order(
                quote_id=quote.id, ask_id=ask.id, buyer_id=ask.buyer_id,
                transfer_to="buyer@example.test", subtotal_paise=10000,
                delivery_fee_paise=0, buyer_fee_paise=0, seller_fee_paise=0,
                buyer_fee_percent=0, seller_fee_percent=0, total_paise=10000,
                status=OrderStatus.PENDING_PAYMENT,
                created_at=self.now - timedelta(minutes=31),
            )
            db.add(order)
            db.flush()
            order_id = order.id

        with patch.object(jobs, "Cashfree"), patch.object(jobs, "send_order_update_emails") as notify:
            self.assertEqual(jobs.process_payment_jobs(), 0)
            notify.assert_called_once_with(order_id)

        with SessionLocal() as db:
            order = db.get(Order, order_id)
            self.assertIs(order.status, OrderStatus.CANCELLED)
            self.assertIs(order.ask.status, AskStatus.OPEN)
            self.assertIs(order.quote.status, QuoteStatus.REJECTED)
