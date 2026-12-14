import hashlib
import io
import logging
import mimetypes
import os
import re
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

from authlib.integrations.flask_client import OAuth
from botocore.exceptions import BotoCoreError
from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)
import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.utils import secure_filename

from models import (Category, DeliveryFormat, Dispute, DisputeStatus, Listing, ListingStatus,
                    Order, OrderStatus, Payment, PaymentStatus, ProofRecording,
                    Role, TransferProof, User, utcnow)
from models import services
from models.database import SessionLocal, engine, init_db
from notifications import send_order_update_emails
from payment.client import Cashfree, CashfreeError
from storage import (S3_BUCKET, delete_private_object, get_private_object,
                     local_private_path, private_object_exists, put_private_object,
                     upload_existing_local_object)


INSTANCE = ROOT / "instance"
VIDEO_MIMES = {
    ".avi": "video/x-msvideo",
    ".m4v": "video/x-m4v",
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".ogg": "video/ogg",
    ".ogv": "video/ogg",
    ".webm": "video/webm",
}
IST = ZoneInfo("Asia/Kolkata")
log = logging.getLogger("sortmyentries")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
app_env = os.getenv("APP_ENV", "development").lower()
site_url = (os.getenv("SITE_URL") or "http://localhost:5000").rstrip("/")
cookie_secure_setting = os.getenv("COOKIE_SECURE")
secret_key = os.getenv("FLASK_SECRET_KEY")
data_encryption_key = os.getenv("DATA_ENCRYPTION_KEY")
database_url = os.getenv("DATABASE_URL", "sqlite:///instance/sortmyentries.db")
aws_region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
cloudfront_url = (os.getenv("CLOUDFRONT_URL") or "").rstrip("/")
background_tasks_only = os.getenv("BACKGROUND_TASKS_ONLY", "false").lower() == "true"
if app_env not in {"development", "test", "production"}:
    raise RuntimeError("APP_ENV must be development, test, or production.")
if cookie_secure_setting is not None and cookie_secure_setting.lower() not in {"true", "false"}:
    raise RuntimeError("COOKIE_SECURE must be true or false.")
if app_env == "production":
    if cookie_secure_setting is not None and cookie_secure_setting.lower() != "true":
        raise RuntimeError("COOKIE_SECURE must be true in production.")
    if not site_url.startswith("https://"):
        raise RuntimeError("SITE_URL must use HTTPS in production.")
    if not secret_key or len(secret_key) < 32:
        raise RuntimeError("Set FLASK_SECRET_KEY to a secret of at least 32 characters in production.")
    if not data_encryption_key:
        raise RuntimeError("Set DATA_ENCRYPTION_KEY in production.")
    try:
        Fernet(data_encryption_key.encode())
    except (TypeError, ValueError) as exc:
        raise RuntimeError("DATA_ENCRYPTION_KEY must be a valid Fernet key.") from exc
    if not database_url.startswith("postgresql+psycopg://"):
        raise RuntimeError("Production DATABASE_URL must connect to PostgreSQL using psycopg.")
    if parse_qs(urlsplit(database_url).query).get("sslmode", [""])[0] not in {
        "require", "verify-ca", "verify-full"
    }:
        raise RuntimeError("Production DATABASE_URL must enable PostgreSQL TLS with sslmode=require or stronger.")
    if not aws_region:
        raise RuntimeError("Set AWS_REGION for production AWS services.")
    if not S3_BUCKET:
        raise RuntimeError("Set S3_BUCKET for private upload storage in production.")
    if not os.getenv("SES_FROM_EMAIL"):
        raise RuntimeError("Set SES_FROM_EMAIL to a verified SES sender in production.")
    if not cloudfront_url.startswith("https://"):
        raise RuntimeError("Set CLOUDFRONT_URL to the HTTPS CloudFront distribution URL in production.")
    required_settings = ["CASHFREE_CLIENT_ID", "CASHFREE_CLIENT_SECRET"]
    if not background_tasks_only:
        required_settings.extend((
            "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "ADMIN_EMAILS",
            "CASHFREE_BUSINESS_TYPE",
        ))
    for required_setting in required_settings:
        if not os.getenv(required_setting):
            raise RuntimeError(f"Set {required_setting} for production.")

app = Flask(__name__, template_folder="templates", static_folder="static")
app.config.update(
    SECRET_KEY=secret_key or os.urandom(32),
    APP_ENV=app_env,
    CASHFREE_ENV=os.getenv("CASHFREE_ENV", "sandbox").lower(),
    SITE_URL=site_url,
    CLOUDFRONT_URL=cloudfront_url,
    STATIC_ASSET_VERSION=os.getenv("STATIC_ASSET_VERSION", ""),
    MAX_CONTENT_LENGTH=50 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(cookie_secure_setting or "true").lower() == "true",
)
oauth = OAuth(app)
GOOGLE_OAUTH_ENABLED = bool(os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET"))
if GOOGLE_OAUTH_ENABLED:
    oauth.register(
        name="google",
        client_id=os.environ["GOOGLE_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )

if app_env != "production":
    init_db()


@app.cli.command("init-db")
def initialize_database():
    """Create missing tables for a fresh database; use SQL migrations for upgrades."""
    init_db()


@app.after_request
def set_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if app.config["APP_ENV"] == "production":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


@app.context_processor
def inject_globals():
    def asset_url(filename):
        path = url_for("static", filename=filename)
        if not cloudfront_url:
            return path
        version = app.config["STATIC_ASSET_VERSION"]
        return f"{cloudfront_url}{path}" + (f"?v={quote(version, safe='')}" if version else "")

    return {
        "current_user": getattr(g, "user", None),
        "csrf_token": csrf_token,
        "asset_url": asset_url,
    }


@app.get("/healthz")
def health_check():
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError:
        log.exception("Application database health check failed.")
        return jsonify(status="unhealthy"), 503
    return jsonify(status="ok")


@app.template_filter("inr")
def inr(amount_paise):
    amount = Decimal(amount_paise) / 100
    if amount == amount.to_integral_value():
        return "₹{:,.0f}".format(amount)
    return "₹{:,.2f}".format(amount)


def csrf_token():
    token = session.get("_csrf_token")
    if token is None:
        token = session["_csrf_token"] = uuid.uuid4().hex
    return token


@app.before_request
def load_user_and_check_csrf():
    g.user = None
    user_id = session.get("user_id")
    if user_id:
        with SessionLocal() as db:
            g.user = db.get(User, uuid.UUID(user_id))
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.endpoint != "cashfree_webhook":
        supplied = request.headers.get("X-CSRF-Token") or request.form.get("_csrf")
        if not supplied or not csrf_token() or supplied != session.get("_csrf_token"):
            abort(400, "Invalid CSRF token")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            flash("Sign in with Google to continue.", "warn")
            return redirect(url_for("login", next=request.full_path))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if g.user.role is not Role.ADMIN:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def parse_uuid(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        abort(404)


def cleanup_uncommitted_upload(storage_key):
    try:
        delete_private_object(storage_key)
    except (BotoCoreError, OSError, ValueError):
        log.exception("Could not clean up uncommitted private upload %s.", storage_key)


def payment_gateway():
    try:
        return Cashfree()
    except KeyError:
        abort(503, "Cashfree credentials are not configured")


def parse_money(value: str) -> int:
    try:
        amount = Decimal(value)
        if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:
            raise InvalidOperation
        return int(amount * 100)
    except (InvalidOperation, ValueError):
        abort(400, "Enter a valid positive price with at most two decimals.")


def public_listing(listing: Listing) -> dict:
    subtotal = listing.unit_price_paise * listing.quantity
    buyer_fee = services.percentage_fee(subtotal, services.BUYER_PLATFORM_FEE_PERCENT)
    seller_fee = services.percentage_fee(subtotal, services.SELLER_PLATFORM_FEE_PERCENT)
    return {
        "id": str(listing.id),
        "event": listing.event_name,
        "category": listing.category.value,
        "city": listing.city,
        "venue": listing.venue,
        "date": listing.event_at.isoformat(),
        "seat": listing.seat,
        "qty": listing.quantity,
        "paid_paise": listing.paid_unit_paise,
        "markup": listing.markup_percent,
        "price_paise": listing.unit_price_paise,
        "subtotal_paise": subtotal,
        "buyer_fee_paise": buyer_fee,
        "buyer_total_paise": subtotal + buyer_fee,
        "seller_fee_paise": seller_fee,
        "seller_payout_paise": subtotal - seller_fee,
        "buyer_fee_percent": services.BUYER_PLATFORM_FEE_PERCENT,
        "seller_fee_percent": services.SELLER_PLATFORM_FEE_PERCENT,
        "format": listing.delivery_format.value,
        "seller": listing.seller.full_name,
        "status": listing.status.value,
    }


def cashfree_phone(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")[-10:]
    if len(digits) != 10:
        abort(400, "Add a valid 10-digit mobile number in account settings before checkout.")
    return digits


@app.errorhandler(services.FlowError)
def handle_flow_error(exc):
    flash(str(exc), "bad")
    return redirect(request.referrer or url_for("index"))


@app.errorhandler(CashfreeError)
def handle_cashfree_error(exc):
    log.error("Cashfree request failed: %s", exc)
    flash("Cashfree could not complete that request. Please retry or check the Cashfree dashboard.", "bad")
    return redirect(request.referrer or url_for("index"))


@app.errorhandler(httpx.HTTPError)
def handle_http_error(exc):
    log.warning("External HTTP request failed: %s", exc)
    flash("Could not reach Cashfree. Please retry in a moment.", "bad")
    return redirect(request.referrer or url_for("index"))


@app.get("/")
@app.get("/index.html")
def index():
    with SessionLocal() as db:
        listings = db.scalars(
            select(Listing).where(Listing.status == ListingStatus.LIVE).order_by(Listing.event_at)
        ).all()
        items = [public_listing(row) for row in listings]
    return render_template("index.html", listings=items)


@app.get("/ticket.html")
def ticket():
    listing_id = request.args.get("id")
    if not listing_id:
        return redirect(url_for("index"))
    with SessionLocal() as db:
        listing = db.get(Listing, parse_uuid(listing_id))
        if listing is None or listing.status is not ListingStatus.LIVE:
            abort(404)
        item = public_listing(listing)
    return render_template("ticket.html", listing=item)


@app.get("/login.html")
def login():
    return render_template("login.html")


@app.get("/auth/google")
def google_login():
    if not GOOGLE_OAUTH_ENABLED:
        abort(503, "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to enable Google sign-in.")
    callback = app.config["SITE_URL"] + url_for("google_callback")
    return oauth.google.authorize_redirect(callback)


@app.get("/auth/google/callback")
def google_callback():
    if not GOOGLE_OAUTH_ENABLED:
        abort(503)
    token = oauth.google.authorize_access_token()
    info = token.get("userinfo") or oauth.google.userinfo()
    email = (info.get("email") or "").strip().lower()
    google_sub = info.get("sub")
    if not email or not google_sub or not info.get("email_verified"):
        abort(401, "Google did not verify this email address.")
    admins = {item.strip().lower() for item in os.getenv("ADMIN_EMAILS", "").split(",") if item.strip()}
    with SessionLocal.begin() as db:
        user = db.scalar(select(User).where(User.google_sub == google_sub))
        if user is None:
            user = db.scalar(select(User).where(User.email == email))
            if user:
                user.google_sub = google_sub
            else:
                user = User(google_sub=google_sub, email=email,
                            full_name=(info.get("name") or email.split("@")[0])[:120],
                            role=Role.ADMIN if email in admins else Role.USER)
                db.add(user)
        user.role = Role.ADMIN if email in admins else Role.USER
        db.flush()
        user_id = str(user.id)
    session.clear()
    session["user_id"] = user_id
    csrf_token()
    destination = request.args.get("next", "")
    if destination.startswith("/") and not destination.startswith("//"):
        return redirect(destination)
    return redirect(url_for("index"))


@app.post("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.post("/sell.html")
@login_required
def submit_listing():
    form = request.form
    try:
        category = Category(form.get("category", ""))
        delivery = DeliveryFormat(form.get("delivery_format", ""))
        quantity = int(form.get("quantity", ""))
        markup = int(form.get("markup_percent", ""))
        event_at = datetime.fromisoformat(form.get("event_at", ""))
        if event_at.tzinfo is None:
            event_at = event_at.replace(tzinfo=IST)
    except (ValueError, TypeError):
        abort(400, "Check the category, delivery format, quantity, markup, and event date.")
    if not 1 <= quantity <= 6 or not 0 <= markup <= 8 or event_at <= utcnow():
        abort(400, "Quantity must be 1–6, markup 0–8%, and the event date must be in the future.")
    for field in ("event_name", "city", "venue", "seat", "booking_platform", "booking_ref", "verification_code"):
        if not form.get(field, "").strip():
            abort(400, f"{field.replace('_', ' ').capitalize()} is required.")
    proof = request.files.get("proof")
    if not proof or not proof.filename or not proof.mimetype.startswith("video/"):
        abort(400, "Upload a video screen recording of the booking proof.")
    content = proof.read()
    if not content or len(content) > 50 * 1024 * 1024:
        abort(400, "The proof recording is empty or larger than 50 MB.")
    digest = hashlib.sha256(content).hexdigest()
    paid = parse_money(form.get("paid_unit_rupees", ""))
    unit_price = services.price_for(paid, markup)
    if unit_price <= 0 or paid > 2**63 - 1 or unit_price * quantity > 2**63 - 1:
        abort(400, "The ticket price exceeds the supported range.")
    listing_id = uuid.uuid4()
    ext = Path(secure_filename(proof.filename)).suffix.lower()
    if ext not in VIDEO_MIMES:
        abort(400, "Use an MP4, WebM, MOV, OGG, or AVI recording.")
    storage_key = f"private/proofs/{uuid.uuid4().hex}{ext}"
    put_private_object(storage_key, content, VIDEO_MIMES[ext])
    try:
        with SessionLocal.begin() as db:
            listing = Listing(
                id=listing_id, seller_id=g.user.id, event_name=form["event_name"].strip()[:200],
                category=category, city=form["city"].strip()[:80], venue=form["venue"].strip()[:200],
                event_at=event_at, seat=form["seat"].strip()[:120], quantity=quantity,
                booking_platform=form["booking_platform"].strip()[:60],
                booking_ref=form["booking_ref"].strip()[:100], delivery_format=delivery,
                paid_unit_paise=paid, markup_percent=markup, unit_price_paise=unit_price,
                verification_code=form["verification_code"].strip()[:16],
                status=ListingStatus.IN_REVIEW,
            )
            db.add(listing)
            db.add(ProofRecording(listing_id=listing_id, storage_key=storage_key,
                                  sha256=digest, size_bytes=len(content),
                                  purge_after=event_at + timedelta(days=15)))
    except IntegrityError:
        cleanup_uncommitted_upload(storage_key)
        flash("That booking reference is already listed or this proof recording was already uploaded.", "bad")
        return redirect(url_for("sell"))
    except SQLAlchemyError:
        cleanup_uncommitted_upload(storage_key)
        raise
    flash("Listing submitted for review.", "ok")
    return redirect(url_for("account"))


@app.get("/sell.html")
@login_required
def sell():
    code = "SM-" + str(uuid.uuid4().int % 9000 + 1000)
    return render_template("sell.html", verification_code=code,
                           categories=list(Category), delivery_formats=list(DeliveryFormat))


@app.post("/seller/payout-setup")
@login_required
def payout_setup():
    pan = request.form.get("pan", "").strip().upper()
    if not re.fullmatch(r"[A-Z]{5}[0-9]{4}[A-Z]", pan):
        abort(400, "Enter a valid PAN.")
    business_type = os.getenv("CASHFREE_BUSINESS_TYPE")
    if not business_type:
        abort(503, "Set CASHFREE_BUSINESS_TYPE to the value enabled for your Cashfree Easy Split account.")
    gateway = payment_gateway()
    with SessionLocal() as db:
        user = db.get(User, g.user.id)
        if not user.upi_id or not user.phone:
            abort(400, "Add your phone number and UPI ID in Account settings first.")
        vendor_id = user.cashfree_vendor_id or f"s_{user.id.hex}"
        gateway.create_vendor(vendor_id, re.sub(r"[^A-Za-z0-9 ./&-]", "", user.full_name),
                              user.email, cashfree_phone(user.phone), user.upi_id, pan, business_type)
    with SessionLocal.begin() as db:
        db.get(User, g.user.id).cashfree_vendor_id = vendor_id
    flash("Seller payout details submitted to Cashfree.", "ok")
    return redirect(url_for("sell"))


@app.get("/account.html")
@login_required
def account():
    with SessionLocal() as db:
        user = db.get(User, g.user.id)
        listings = db.scalars(select(Listing).where(Listing.seller_id == user.id)
                              .order_by(Listing.created_at.desc())).all()
    return render_template("account.html", user=user, listings=listings)


@app.post("/account.html")
@login_required
def update_account():
    phone = request.form.get("phone", "").strip()
    if phone and (len(re.sub(r"\D", "", phone)) < 10 or len(phone) > 20):
        abort(400, "Enter a valid mobile number.")
    with SessionLocal.begin() as db:
        user = db.get(User, g.user.id)
        next_upi = request.form.get("upi_id", "").strip()[:100] or None
        if user.cashfree_vendor_id and next_upi != user.upi_id:
            abort(400, "Contact support to change your UPI ID after Cashfree payout onboarding.")
        user.full_name = request.form.get("full_name", "").strip()[:120] or user.full_name
        user.phone = phone or None
        user.city = request.form.get("city", "").strip()[:80] or None
        user.upi_id = next_upi
        user.notify_email = request.form.get("notify_email") == "on"
        user.notify_sms = request.form.get("notify_sms") == "on"
        user.notify_whatsapp = request.form.get("notify_whatsapp") == "on"
        user.notify_new_listings = request.form.get("notify_new_listings") == "on"
    flash("Account settings saved.", "ok")
    return redirect(url_for("account"))


@app.get("/order.html")
@login_required
def orders():
    with SessionLocal() as db:
        user = db.get(User, g.user.id)
        bought = db.scalars(select(Order).where(Order.buyer_id == user.id)
                            .order_by(Order.created_at.desc())).all()
        selling = db.scalars(select(Order).join(Listing).where(Listing.seller_id == user.id)
                             .order_by(Order.created_at.desc())).all()
        order_ids = {row.id for row in bought + selling}
        rows = db.scalars(select(Order).where(Order.id.in_(order_ids))
                          .order_by(Order.created_at.desc())).all() if order_ids else []
        data = []
        for order in rows:
            data.append({
                "id": order.id, "status": order.status.value, "created_at": order.created_at,
                "transfer_due_at": order.transfer_due_at, "total_paise": order.total_paise,
                "subtotal_paise": order.subtotal_paise,
                "buyer_fee_paise": order.buyer_fee_paise,
                "seller_fee_paise": order.seller_fee_paise,
                "buyer_fee_percent": order.buyer_fee_percent,
                "seller_fee_percent": order.seller_fee_percent,
                "seller_payout_paise": (order.payout.amount_paise if order.payout
                                        else order.subtotal_paise - order.seller_fee_paise),
                "transfer_to": order.transfer_to, "is_buyer": order.buyer_id == user.id,
                "listing": public_listing(order.listing),
                "events": list(reversed(order.events)),
                "transfer_proofs": db.scalars(select(TransferProof).where(
                    TransferProof.order_id == order.id)).all(),
            })
    return render_template("order.html", orders=data)


@app.post("/checkout/<listing_id>")
@login_required
def checkout(listing_id):
    transfer_to = request.form.get("transfer_to", "").strip()
    if len(transfer_to) < 5 or len(transfer_to) > 320:
        abort(400, "Enter the phone number or email address used by your ticketing app.")
    gateway = payment_gateway()
    with SessionLocal.begin() as db:
        buyer = db.get(User, g.user.id)
        phone = cashfree_phone(buyer.phone)
        order = services.create_order(db, parse_uuid(listing_id), buyer.id, transfer_to)
        order_id, amount = order.id, order.total_paise
        customer = {"customer_id": buyer.id.hex, "customer_name": buyer.full_name,
                    "customer_email": buyer.email, "customer_phone": phone}
    try:
        site_url = app.config["SITE_URL"]
        result = gateway.create_order(order_id.hex, amount, customer,
                                      f"{site_url}/order.html",
                                      f"{site_url}/webhooks/cashfree")
    except (CashfreeError, httpx.HTTPError, ValueError):
        with SessionLocal.begin() as db:
            order = db.get(Order, order_id, with_for_update=True)
            if order.status is OrderStatus.PENDING_PAYMENT:
                order.status = OrderStatus.CANCELLED
                order.listing.status = ListingStatus.LIVE
        raise
    payment_session_id = result.get("payment_session_id") if isinstance(result, dict) else None
    if not payment_session_id:
        with SessionLocal.begin() as db:
            order = db.get(Order, order_id, with_for_update=True)
            if order.status is OrderStatus.PENDING_PAYMENT:
                order.status = OrderStatus.CANCELLED
                order.listing.status = ListingStatus.LIVE
        abort(502, "Cashfree did not return a payment session.")
    return render_template("checkout.html", payment_session_id=payment_session_id)


@app.post("/orders/<order_id>/transferred")
@login_required
def mark_transferred(order_id):
    proof = request.files.get("proof")
    if not proof or not proof.filename:
        abort(400, "Upload transfer evidence before marking the ticket as transferred.")
    if not (proof.mimetype.startswith(("image/", "video/")) or proof.mimetype == "application/pdf"):
        abort(400, "Transfer proof must be an image, video, or PDF.")
    content = proof.read()
    if not content or len(content) > 20 * 1024 * 1024:
        abort(400, "The transfer evidence is empty or larger than 20 MB.")
    ext = Path(secure_filename(proof.filename)).suffix.lower()[:10] or ".proof"
    storage_key = f"private/transfers/{uuid.uuid4().hex}{ext}"
    put_private_object(storage_key, content, proof.mimetype)
    try:
        with SessionLocal.begin() as db:
            order_uuid = parse_uuid(order_id)
            services.mark_transferred(db, order_uuid, g.user.id)
            db.add(TransferProof(order_id=order_uuid,
                                 storage_key=storage_key))
    except Exception:
        cleanup_uncommitted_upload(storage_key)
        raise
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash("Ticket transfer has been recorded.", "ok")
    return redirect(url_for("orders"))


@app.post("/orders/<order_id>/confirm")
@login_required
def confirm_receipt(order_id):
    order_uuid = parse_uuid(order_id)
    with SessionLocal.begin() as db:
        services.confirm_receipt(db, order_uuid, g.user.id)
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash("Receipt confirmed. Seller payout is now pending admin release.", "ok")
    return redirect(url_for("orders"))


@app.post("/orders/<order_id>/dispute")
@login_required
def dispute(order_id):
    reason = request.form.get("reason", "").strip()
    if not reason:
        abort(400, "Explain the issue.")
    order_uuid = parse_uuid(order_id)
    with SessionLocal.begin() as db:
        services.open_dispute(db, order_uuid, g.user.id, reason[:1000])
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash("Dispute opened. Seller payout is frozen pending review.", "ok")
    return redirect(url_for("orders"))


@app.get("/admin.html")
@admin_required
def admin():
    with SessionLocal() as db:
        review = db.scalars(select(Listing).where(Listing.status == ListingStatus.IN_REVIEW)
                            .order_by(Listing.created_at)).all()
        payouts = db.scalars(select(Order).where(Order.status == OrderStatus.PAYOUT_PENDING)
                             .order_by(Order.created_at)).all()
        disputes = db.scalars(select(Dispute).where(Dispute.status == DisputeStatus.OPEN)
                              .order_by(Dispute.created_at)).all()
        review_items = [{"listing": public_listing(row), "id": row.id,
                         "seller": row.seller.full_name,
                         "booking_ref": row.booking_ref,
                         "proof": next((r.id for r in row.recordings if not r.purged_at), None)}
                        for row in review]
        payout_items = [{"id": o.id, "listing": public_listing(o.listing),
                         "seller": o.listing.seller.full_name,
                         "upi": o.payout.upi_id if o.payout else "",
                         "amount": o.payout.amount_paise if o.payout else 0,
                         "subtotal": o.subtotal_paise,
                         "seller_fee": o.seller_fee_paise,
                         "buyer_fee": o.buyer_fee_paise,
                         "buyer_total": o.total_paise,
                         "seller_fee_percent": o.seller_fee_percent,
                         "buyer_fee_percent": o.buyer_fee_percent,
                         "released": o.payout.cashfree_released_at if o.payout else None}
                        for o in payouts]
        dispute_items = [{"id": d.id, "reason": d.reason, "listing": public_listing(d.order.listing),
                          "amount": d.order.total_paise,
                          "proofs": db.scalars(select(TransferProof).where(
                              TransferProof.order_id == d.order_id)).all()} for d in disputes]
    return render_template("admin.html", reviews=review_items, payouts=payout_items,
                           disputes=dispute_items)


@app.get("/admin/proofs/<recording_id>")
@admin_required
def view_proof(recording_id):
    from flask import send_file
    with SessionLocal() as db:
        recording = db.get(ProofRecording, parse_uuid(recording_id))
        if not recording or recording.purged_at:
            abort(404)
        storage_key = recording.storage_key
    suffix = Path(storage_key.replace("\\", "/")).suffix.lower()
    if suffix not in VIDEO_MIMES:
        abort(404)
    try:
        content = get_private_object(storage_key)
    except FileNotFoundError:
        abort(404)
    normalized_key = storage_key.replace("\\", "/")
    response = send_file(io.BytesIO(content), mimetype=VIDEO_MIMES[suffix],
                         download_name=Path(normalized_key).name, as_attachment=False)
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


@app.get("/orders/<order_id>/proofs/<proof_id>")
@login_required
def view_transfer_proof(order_id, proof_id):
    from flask import send_file
    with SessionLocal() as db:
        order = db.get(Order, parse_uuid(order_id))
        proof = db.get(TransferProof, parse_uuid(proof_id))
        if not order or not proof or proof.order_id != order.id:
            abort(404)
        is_admin = g.user.role is Role.ADMIN
        is_party = order.buyer_id == g.user.id or order.listing.seller_id == g.user.id
        if not (is_admin or is_party):
            abort(403)
        storage_key = proof.storage_key
        if not storage_key:
            abort(404)
    try:
        content = get_private_object(storage_key)
    except FileNotFoundError:
        abort(404)
    normalized_key = storage_key.replace("\\", "/")
    content_type = mimetypes.guess_type(normalized_key)[0] or "application/octet-stream"
    response = send_file(io.BytesIO(content), mimetype=content_type,
                         download_name=Path(normalized_key).name, as_attachment=True)
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


@app.post("/admin/listings/<listing_id>/review")
@admin_required
def review_listing(listing_id):
    approved = request.form.get("decision") == "approve"
    checks = {name: request.form.get(name) == "on" for name in (
        "name_matches", "event_matches", "booking_ref_matches",
        "price_matches", "code_visible", "no_editing_signs",
    )}
    reason = request.form.get("reason", "").strip() or None
    with SessionLocal.begin() as db:
        services.review_listing(db, parse_uuid(listing_id), g.user.id, approved, checks, reason)
    flash("Listing approved." if approved else "Listing rejected.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/orders/<order_id>/release")
@admin_required
def release_payout(order_id):
    gateway = payment_gateway()
    order_uuid = parse_uuid(order_id)
    with SessionLocal() as db:
        order = db.get(Order, order_uuid)
        if not order or order.status is not OrderStatus.PAYOUT_PENDING or not order.payout:
            raise services.FlowError("No payout pending")
        vendor_id = order.listing.seller.cashfree_vendor_id
        if not vendor_id:
            raise services.FlowError("Seller must complete Cashfree payout setup first")
        amount = order.payout.amount_paise
        already_released = order.payout.cashfree_released_at is not None
    if not already_released:
        gateway.split_after_payment(order_uuid.hex, vendor_id, amount)
        gateway.make_eligible_now(order_uuid.hex, vendor_id)
        with SessionLocal.begin() as db:
            order = db.get(Order, order_uuid, with_for_update=True)
            if order.payout.cashfree_released_at is None:
                order.payout.cashfree_released_at = utcnow()
                db.add(services.OrderEvent(order_id=order_uuid, actor_id=g.user.id,
                                           message="Cashfree seller settlement released for processing."))
        send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash("Cashfree settlement released for processing. Confirm paid after checking the actual settlement in Cashfree.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/orders/<order_id>/paid")
@admin_required
def confirm_payout(order_id):
    utr = request.form.get("utr", "").strip()
    if len(utr) < 6 or len(utr) > 64:
        abort(400, "Enter the actual Cashfree settlement reference / UTR.")
    with SessionLocal.begin() as db:
        order = db.get(Order, parse_uuid(order_id))
        if not order or not order.payout or not order.payout.cashfree_released_at:
            raise services.FlowError("Release the Cashfree settlement before confirming payment")
        order_uuid = order.id
        services.issue_payout(db, order_uuid, g.user.id, utr)
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash("Payout marked paid.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/disputes/<dispute_id>/resolve")
@admin_required
def resolve_dispute(dispute_id):
    refund_buyer = request.form.get("decision") == "refund"
    note = request.form.get("note", "").strip()
    if not note:
        abort(400, "Add a resolution note.")
    dispute_uuid = parse_uuid(dispute_id)
    with SessionLocal.begin() as db:
        dispute_record = db.get(Dispute, dispute_uuid)
        if not dispute_record:
            abort(404)
        order_uuid = dispute_record.order_id
        services.resolve_dispute(db, dispute_uuid, g.user.id, refund_buyer, note[:1000])
    send_order_update_emails(order_uuid)
    flash("Dispute resolved. Any refund will be processed by the scheduled jobs.", "ok")
    return redirect(url_for("admin"))


@app.post("/webhooks/cashfree")
def cashfree_webhook():
    raw = request.get_data(cache=True)
    try:
        gateway = payment_gateway()
    except Exception:
        log.exception("Cashfree webhook received but gateway credentials are unavailable")
        return jsonify(error="Webhook verification unavailable"), 503
    if not gateway.verify_webhook(raw, request.headers.get("x-webhook-timestamp", ""),
                                  request.headers.get("x-webhook-signature", "")):
        return jsonify(error="Bad signature"), 401
    try:
        event = request.get_json(force=True)
    except Exception:
        return jsonify(error="Invalid JSON"), 400
    if not isinstance(event, dict) or not isinstance(event.get("data", {}), dict):
        return jsonify(error="Invalid event structure"), 400
    kind, data = event.get("type"), event.get("data", {})
    if kind == "PAYMENT_SUCCESS_WEBHOOK":
        try:
            order_id = uuid.UUID(data["order"]["order_id"])
            payment = data["payment"]
            provider_payment_id = str(payment["cf_payment_id"])
            amount_paise = int(Decimal(str(payment["payment_amount"])) * 100)
        except (KeyError, ValueError, TypeError, InvalidOperation):
            return jsonify(error="Invalid payment event"), 400
        late_payment = False
        notification_needed = False
        with SessionLocal.begin() as db:
            existing = db.scalar(select(Payment).where(
                Payment.provider_payment_id == provider_payment_id))
            if existing:
                return jsonify(ok=True)
            order = db.get(Order, order_id, with_for_update=True)
            if order is None:
                return jsonify(error="Unknown order"), 404
            if order.status is OrderStatus.PENDING_PAYMENT and order.total_paise == amount_paise:
                services.payment_succeeded(db, order_id, "cashfree", provider_payment_id,
                                           amount_paise, payment.get("payment_group") or "unknown")
                notification_needed = True
            elif order.payment is None:
                db.add(Payment(order_id=order.id, provider="cashfree",
                               provider_payment_id=provider_payment_id, amount_paise=amount_paise,
                               method=payment.get("payment_group") or "unknown",
                               status=PaymentStatus.REFUND_PENDING))
                order.status = OrderStatus.CANCELLED
                if order.listing.status is ListingStatus.RESERVED:
                    order.listing.status = ListingStatus.LIVE
                db.add(services.OrderEvent(order_id=order.id,
                                           message="Late or mismatched Cashfree payment. Refund queued."))
                notification_needed = True
            else:
                late_payment = True
        if late_payment:
            gateway.refund(order_id.hex, f"late_{provider_payment_id}", amount_paise)
        if notification_needed:
            send_order_update_emails(order_id)
    elif kind == "REFUND_STATUS_WEBHOOK":
        refund = data.get("refund", {})
        if refund.get("refund_status") == "SUCCESS":
            notification_order_id = None
            with SessionLocal.begin() as db:
                payment = db.scalar(select(Payment).where(
                    Payment.provider_payment_id == str(refund.get("cf_payment_id"))))
                if payment and payment.status is not PaymentStatus.REFUNDED:
                    payment.status = PaymentStatus.REFUNDED
                    if payment.order.status is OrderStatus.CANCELLED:
                        payment.order.status = OrderStatus.REFUNDED
                    notification_order_id = payment.order_id
                    db.add(services.OrderEvent(order_id=payment.order_id,
                                               message="Cashfree refund completed."))
            if notification_order_id:
                send_order_update_emails(notification_order_id)
    return jsonify(ok=True)


@app.cli.command("jobs")
def run_jobs():
    """Reconcile overdue orders and process pending refunds."""
    process_payment_jobs()


def process_payment_jobs():
    gateway = payment_gateway()
    now = utcnow()
    notification_order_ids = set()
    with SessionLocal.begin() as db:
        stale_ids = db.scalars(select(Order.id).where(
            Order.status == OrderStatus.PENDING_PAYMENT,
            Order.created_at < now - timedelta(minutes=20)
        ).with_for_update(skip_locked=True)).all()
        overdue_ids = db.scalars(select(Order.id).where(
            Order.status == OrderStatus.AWAITING_TRANSFER,
            Order.transfer_due_at < now
        ).with_for_update(skip_locked=True)).all()
        services.cancel_unpaid_orders(db, timedelta(minutes=20))
        services.refund_overdue_transfers(db)
        payment_ids = db.scalars(select(Payment.id).where(
            Payment.status == PaymentStatus.REFUND_PENDING)).all()
        notification_order_ids.update(stale_ids)
        notification_order_ids.update(overdue_ids)
    for order_id in notification_order_ids:
        send_order_update_emails(order_id)
    processed_refunds = 0
    for payment_id in payment_ids:
        try:
            notification_order_id = None
            with SessionLocal.begin() as db:
                payment = db.get(Payment, payment_id, with_for_update=True)
                if payment and payment.status is PaymentStatus.REFUND_PENDING:
                    result = gateway.refund(payment.order_id.hex, f"rf_{payment.id.hex}",
                                           payment.amount_paise)
                    if result.get("refund_status") == "SUCCESS":
                        payment.status = PaymentStatus.REFUNDED
                        if payment.order.status is OrderStatus.CANCELLED:
                            payment.order.status = OrderStatus.REFUNDED
                        notification_order_id = payment.order_id
                        db.add(services.OrderEvent(order_id=payment.order_id,
                                                   message="Cashfree refund completed."))
            if notification_order_id:
                processed_refunds += 1
                send_order_update_emails(notification_order_id)
        except (CashfreeError, httpx.HTTPError, ValueError):
            log.exception("Cashfree refund failed for %s", payment_id)
    return processed_refunds


def purge_expired_recordings(db, now):
    expired_proofs = db.scalars(select(ProofRecording).join(Listing).where(
        Listing.event_at <= now - timedelta(days=15))).all()
    deleted = 0
    for proof in expired_proofs:
        has_open_dispute = db.scalar(select(Dispute.id).join(Order).where(
            Order.listing_id == proof.listing_id, Dispute.status == DisputeStatus.OPEN).limit(1))
        if has_open_dispute:
            continue
        try:
            delete_private_object(proof.storage_key)
        except (OSError, ValueError):
            log.exception("Could not purge expired proof recording %s", proof.id)
            continue
        db.delete(proof)
        deleted += 1
    return deleted


@app.cli.command("migrate-private-uploads-to-s3")
def migrate_private_uploads_to_s3():
    """Copy existing local proof and transfer files to the configured private S3 bucket."""
    if not S3_BUCKET:
        raise RuntimeError("Set S3_BUCKET before migrating private uploads.")
    with SessionLocal() as db:
        keys = db.scalars(select(ProofRecording.storage_key)).all()
        keys.extend(db.scalars(select(TransferProof.storage_key).where(
            TransferProof.storage_key.is_not(None))).all())
    uploaded = 0
    missing = []
    for key in set(keys):
        if private_object_exists(key):
            continue
        if not local_private_path(key).is_file():
            log.error("Local private upload is missing during S3 migration: %s", key)
            missing.append(key)
            continue
        upload_existing_local_object(key)
        uploaded += 1
    if missing:
        raise RuntimeError(f"S3 migration copied {uploaded} objects but {len(missing)} local files were missing.")
    print(f"Copied {uploaded} private uploads to S3.")


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "false").lower() == "true")
