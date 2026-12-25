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
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

from authlib.integrations.flask_client import OAuth
from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)
import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.utils import secure_filename

from cities import INDIAN_CITIES
from models import (AdminAuditLog, AskStatus, BuyerAsk, Category, DeliveryFormat, Dispute,
                    DisputeStatus,
                    MAX_MARKUP_PERCENT, Order, OrderStatus, Payment, PaymentStatus,
                    OperationalEvent, ProofKind, ProofRecording, ProofUploader,
                    QuoteStatus, Role, SellerQuote, TransferProof, User, utcnow)
from models import services
from models.database import SessionLocal, engine, init_db
from notifications import send_order_update_emails
from payment.client import Cashfree, CashfreeError
from payment.porter import PorterClient, PorterError
from storage import (S3_BUCKET, delete_private_object, get_private_object,
                     local_private_path, private_object_exists, put_private_object,
                     upload_existing_local_object)
from background_jobs import process_payment_jobs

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
SELLER_DELIVERY_FORMATS = {
    DeliveryFormat.APP_TRANSFER: "Digital (Official organizer transfer)",
    DeliveryFormat.COURIER: "Physical (Porter delivery)",
}
DELIVERY_FORMAT_LABELS = {
    **SELLER_DELIVERY_FORMATS,
    DeliveryFormat.QR_FORWARD: "QR code forwarding",
    DeliveryFormat.PDF: "PDF ticket",
}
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
    MAX_CONTENT_LENGTH=65 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(cookie_secure_setting or "true").lower() == "true",
    TEMPLATES_AUTO_RELOAD=app_env == "development",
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
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.context_processor
def inject_globals():
    def asset_url(filename):
        cf = app.config["CLOUDFRONT_URL"]
        base = f"{cf}/static/{filename}" if cf else url_for("static", filename=filename)
        ver = app.config["STATIC_ASSET_VERSION"]
        return f"{base}?v={ver}" if ver else base

    return {
        "current_user": g.get("user"),
        "csrf_token": csrf_token,
        "google_oauth_enabled": GOOGLE_OAUTH_ENABLED,
        "asset_url": asset_url,
    }


@app.get("/healthz")
def health_check():
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
    except SQLAlchemyError:
        log.exception("Database health check failed")
        return jsonify(status="unhealthy"), 503
    return jsonify(status="ok")


@app.template_filter("inr")
def inr(amount_paise):
    rupees, paise = divmod(int(amount_paise), 100)
    return f"₹{rupees:,}.{paise:02d}" if paise else f"₹{rupees:,}"


def csrf_token():
    token = session.get("_csrf")
    if not token:
        token = os.urandom(16).hex()
        session["_csrf"] = token
    return token


@app.before_request
def load_user_and_check_csrf():
    user_id = session.get("user_id")
    with SessionLocal() as db:
        g.user = db.get(User, uuid.UUID(user_id)) if user_id else None
    if g.user and g.user.is_suspended:
        session.clear()
        g.user = None
        flash("This account is suspended. Contact support if you believe this is an error.", "bad")
    if request.method == "POST" and not request.path.startswith("/webhooks/"):
        sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token")
        if not sent or sent != session.get("_csrf"):
            abort(403, "Security token expired. Reload the page and try again.")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.user:
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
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


def require_admin_confirmation():
    if request.form.get("confirm") != "on":
        abort(400, "Confirm this administrative action.")
    reason = request.form.get("reason", "").strip()
    if not reason:
        abort(400, "Provide a reason for this administrative action.")
    if len(reason) > 1000:
        abort(400, "The reason must be 1000 characters or fewer.")
    return reason


def parse_uuid(value):
    try:
        return uuid.UUID(value)
    except ValueError:
        abort(404)


def locked_order(db, order_id):
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update()
                      .execution_options(populate_existing=True))
    if order is None:
        abort(404)
    return order


def cleanup_uncommitted_upload(storage_key):
    try:
        delete_private_object(storage_key)
    except Exception:
        log.exception("Failed to remove uncommitted upload %s", storage_key)


def detect_proof_type(content):
    if content.startswith(b"%PDF-"):
        return ProofKind.PDF, "application/pdf", ".pdf"
    if (content.startswith(b"\x89PNG\r\n\x1a\n") or content.startswith(b"\xff\xd8\xff")
            or content.startswith((b"GIF87a", b"GIF89a"))):
        mime = "image/png" if content.startswith(b"\x89PNG") else (
            "image/jpeg" if content.startswith(b"\xff\xd8\xff") else "image/gif"
        )
        return ProofKind.IMAGE, mime, mimetypes.guess_extension(mime)
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ProofKind.IMAGE, "image/webp", ".webp"
    if content.startswith(b"BM"):
        return ProofKind.IMAGE, "image/bmp", ".bmp"
    if content.startswith((b"II*\x00", b"MM\x00*")):
        return ProofKind.IMAGE, "image/tiff", ".tiff"
    if content.startswith(b"\x00\x00\x01\x00"):
        return ProofKind.IMAGE, "image/x-icon", ".ico"
    if len(content) >= 12 and content[4:8] == b"ftyp":
        brand = content[8:12]
        if brand in {b"avif", b"avis"}:
            return ProofKind.IMAGE, "image/avif", ".avif"
        if brand in {b"heic", b"heix", b"mif1", b"msf1"}:
            return ProofKind.IMAGE, "image/heic", ".heic"
        if brand == b"qt  ":
            return ProofKind.VIDEO, "video/quicktime", ".mov"
        return ProofKind.VIDEO, "video/mp4", ".mp4"
    if content.startswith(b"\x1aE\xdf\xa3"):
        return ProofKind.VIDEO, "video/webm", ".webm"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"AVI ":
        return ProofKind.VIDEO, "video/x-msvideo", ".avi"
    if content.startswith(b"OggS"):
        return ProofKind.VIDEO, "video/ogg", ".ogv"
    abort(400, "File contents must be a valid video, image, or PDF.")


def read_proof_upload(upload, max_bytes, required_kind=None):
    content = upload.stream.read(max_bytes + 1)
    if not content:
        abort(400, "The uploaded proof is empty.")
    if len(content) > max_bytes:
        abort(400, f"The uploaded proof exceeds {max_bytes // (1024 * 1024)} MB.")
    kind, content_type, suffix = detect_proof_type(content)
    if required_kind and kind is not required_kind:
        abort(400, f"Upload a valid {required_kind.value} file.")
    return content, kind, content_type, suffix


def payment_gateway():
    try:
        return Cashfree(production=app.config["CASHFREE_ENV"] == "production")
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


def _ist_display(dt: datetime) -> tuple[str, str]:
    if dt.tzinfo is None:
        ist_dt = dt.replace(tzinfo=IST)
    else:
        ist_dt = dt.astimezone(IST)
    return ist_dt.isoformat(), ist_dt.strftime("%d %b %Y, %I:%M %p")


def _ist_date_display(dt: datetime) -> tuple[str, str]:
    if dt.tzinfo is None:
        ist_dt = dt.replace(tzinfo=IST)
    else:
        ist_dt = dt.astimezone(IST)
    return ist_dt.date().isoformat(), ist_dt.strftime("%d %b %Y")


def public_ask(ask: BuyerAsk) -> dict:
    iso_date, display_date = _ist_date_display(ask.event_at)
    pending_quotes = [q for q in ask.quotes if q.status is QuoteStatus.PENDING]
    return {
        "id": str(ask.id),
        "buyer_id": str(ask.buyer_id),
        "buyer_name": ask.buyer.full_name,
        "event": ask.event_name,
        "category": ask.category.value,
        "city": ask.city,
        "venue": ask.venue,
        "date": iso_date,
        "date_display": display_date,
        "ticket_category": ask.ticket_category,
        "qty": ask.quantity,
        "budget_paise": ask.budget_unit_paise,
        "budget_total_paise": ask.budget_unit_paise * ask.quantity,
        "status": ask.status.value,
        "quote_count": len(pending_quotes),
    }


def public_quote(quote: SellerQuote) -> dict:
    subtotal = quote.unit_price_paise * quote.quantity
    delivery_fee = (services.porter_delivery_fee_paise()
                    if quote.delivery_format is DeliveryFormat.COURIER else 0)
    buyer_fee = services.percentage_fee(subtotal, services.BUYER_PLATFORM_FEE_PERCENT)
    seller_fee = services.percentage_fee(subtotal, services.SELLER_PLATFORM_FEE_PERCENT)
    ask_event_date = (
        quote.ask.event_at.replace(tzinfo=IST)
        if quote.ask.event_at.tzinfo is None
        else quote.ask.event_at.astimezone(IST)
    ).date()
    quote_event_at = (
        datetime.combine(ask_event_date, quote.event_time, tzinfo=IST)
        if quote.event_time is not None else quote.ask.event_at
    )
    iso_date, display_date = _ist_display(quote_event_at)
    proof_id = next((r.id for r in quote.recordings if not r.purged_at), None)
    return {
        "id": str(quote.id),
        "ask_id": str(quote.ask_id),
        "seller_id": str(quote.seller_id),
        "seller": quote.seller.full_name,
        "seller_verified": quote.seller.is_verified_seller,
        "event": quote.event_name,
        "category": quote.ask.category.value,
        "city": quote.ask.city,
        "venue": quote.ask.venue,
        "date": iso_date,
        "date_display": display_date,
        "ticket_type": quote.ticket_type,
        "qty": quote.quantity,
        "paid_paise": quote.paid_unit_paise,
        "markup": quote.markup_percent,
        "price_paise": quote.unit_price_paise,
        "within_budget": quote.unit_price_paise <= quote.ask.budget_unit_paise,
        "subtotal_paise": subtotal,
        "delivery_fee_paise": delivery_fee,
        "buyer_fee_paise": buyer_fee,
        "buyer_total_paise": subtotal + delivery_fee + buyer_fee,
        "seller_fee_paise": seller_fee,
        "seller_payout_paise": subtotal - seller_fee,
        "buyer_fee_percent": services.BUYER_PLATFORM_FEE_PERCENT,
        "seller_fee_percent": services.SELLER_PLATFORM_FEE_PERCENT,
        "delivery_format": quote.delivery_format.value,
        "format": DELIVERY_FORMAT_LABELS[quote.delivery_format],
        "masking_confirmed": quote.masking_confirmed,
        "proof_id": str(proof_id) if proof_id else None,
        "status": quote.status.value,
        "rejection_reason": quote.rejection_reason,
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


@app.errorhandler(PorterError)
def handle_porter_error(exc):
    log.error("Porter request failed: %s", exc)
    flash("Porter could not complete the pickup booking. Please retry.", "bad")
    return redirect(request.referrer or url_for("orders"))


@app.errorhandler(httpx.HTTPError)
def handle_http_error(exc):
    log.warning("External HTTP request failed: %s", exc)
    flash("Could not reach external service. Please retry in a moment.", "bad")
    return redirect(request.referrer or url_for("index"))


@app.get("/")
@app.get("/index.html")
def index():
    with SessionLocal() as db:
        asks = db.scalars(
            select(BuyerAsk).where(BuyerAsk.status == AskStatus.OPEN).order_by(BuyerAsk.event_at)
        ).all()
        items = [public_ask(row) for row in asks]
    return render_template("index.html", asks=items)


@app.get("/ask.html")
@login_required
def new_ask():
    return render_template("ask.html", categories=list(Category), cities=INDIAN_CITIES)


@app.post("/ask.html")
@login_required
def submit_ask():
    form = request.form
    try:
        category = Category(form.get("category", ""))
        quantity = int(form.get("quantity", ""))
        event_at = datetime.strptime(
            form.get("event_date", ""), "%Y-%m-%d"
        ).replace(tzinfo=IST)
    except (ValueError, TypeError):
        abort(400, "Check the category, quantity, and event date.")
    if not 1 <= quantity <= 6 or event_at.date() < datetime.now(IST).date():
        abort(400, "Quantity must be 1–6 and the event date must be today or later.")
    for field in ("event_name", "city", "ticket_category"):
        if not form.get(field, "").strip():
            abort(400, f"{field.replace('_', ' ').capitalize()} is required.")
    if "," in form["ticket_category"]:
        abort(400, "Enter one ticket category only; use a separate ask for each category.")
    city = form["city"].strip()
    if city == "__other__":
        city = form.get("other_city", "").strip()
        if not city or len(city) > 80:
            abort(400, "Enter a city name no longer than 80 characters.")
    elif city not in INDIAN_CITIES:
        abort(400, "Select a city from the list or choose Other.")
    budget_paise = parse_money(form.get("budget_unit_rupees", ""))
    if budget_paise * quantity > 2**63 - 1:
        abort(400, "Budget exceeds the supported range.")

    with SessionLocal.begin() as db:
        ask = services.create_ask(
            db,
            buyer_id=g.user.id,
            event_name=form["event_name"],
            category=category,
            city=city,
            venue=form.get("venue", ""),
            event_at=event_at,
            ticket_category=form["ticket_category"],
            quantity=quantity,
            budget_unit_paise=budget_paise,
        )
        ask_id = ask.id
    flash("Your ask is live! Verified sellers can now submit quotes with masked proof.", "ok")
    return redirect(url_for("view_ask", ask_id=ask_id))


@app.get("/ask/<ask_id>")
def view_ask(ask_id):
    ask_uuid = parse_uuid(ask_id)
    with SessionLocal() as db:
        ask = db.get(BuyerAsk, ask_uuid)
        if ask is None:
            abort(404)
        ask_data = public_ask(ask)
        is_buyer = bool(g.user and ask.buyer_id == g.user.id)
        if is_buyer:
            visible_quotes = [public_quote(q) for q in ask.quotes]
        elif g.user:
            visible_quotes = [public_quote(q) for q in ask.quotes if q.seller_id == g.user.id]
        else:
            visible_quotes = []
    return render_template("ask_detail.html", ask=ask_data, quotes=visible_quotes, is_buyer=is_buyer)


@app.post("/asks/<ask_id>/cancel")
@login_required
def cancel_ask(ask_id):
    ask_uuid = parse_uuid(ask_id)
    with SessionLocal.begin() as db:
        services.cancel_ask(db, ask_uuid, g.user.id)
    flash("Ask cancelled.", "ok")
    return redirect(url_for("account"))


@app.get("/ask/<ask_id>/quote")
@login_required
def new_quote(ask_id):
    ask_uuid = parse_uuid(ask_id)
    with SessionLocal() as db:
        ask = db.get(BuyerAsk, ask_uuid)
        if ask is None or ask.status is not AskStatus.OPEN:
            abort(404)
        if ask.buyer_id == g.user.id:
            flash("You cannot submit a quote on your own ask.", "bad")
            return redirect(url_for("view_ask", ask_id=ask_id))
        ask_data = public_ask(ask)
    code = "SM-" + str(uuid.uuid4().int % 9000 + 1000)
    return render_template(
        "quote.html",
        ask=ask_data,
        verification_code=code,
        delivery_formats=SELLER_DELIVERY_FORMATS.items(),
        max_markup=MAX_MARKUP_PERCENT,
        porter_fee_paise=services.porter_delivery_fee_paise(),
    )


@app.post("/ask/<ask_id>/quote")
@login_required
def submit_quote(ask_id):
    ask_uuid = parse_uuid(ask_id)
    form = request.form
    try:
        delivery = DeliveryFormat(form.get("delivery_format", ""))
        quantity = int(form.get("quantity", ""))
        markup = int(form.get("markup_percent", ""))
        event_time = datetime.strptime(form.get("event_time", ""), "%H:%M").time()
    except (ValueError, TypeError):
        abort(400, "Check the event time, delivery format, quantity, and markup percentage.")
    if delivery not in SELLER_DELIVERY_FORMATS:
        abort(400, "Choose Official organizer transfer or Physical ticket via Porter.")
    if not 0 <= markup <= MAX_MARKUP_PERCENT:
        abort(400, f"Markup must be 0–{MAX_MARKUP_PERCENT}% to prevent inflated resale.")
    for field in ("ticket_type", "booking_platform", "booking_ref", "verification_code"):
        if not form.get(field, "").strip():
            abort(400, f"{field.replace('_', ' ').capitalize()} is required.")
    masking_confirmed = form.get("masking_confirmed") == "on"
    if not masking_confirmed:
        abort(400, "Confirm that QR codes, barcodes, booking IDs, name, phone, and email are masked.")

    proof = request.files.get("proof")
    if not proof or not proof.filename or not proof.mimetype.startswith("video/"):
        abort(400, "Record or upload a video screen recording of the ticket proof.")
    content = proof.read()
    if not content or len(content) > 50 * 1024 * 1024:
        abort(400, "The proof recording is empty or larger than 50 MB.")
    digest = hashlib.sha256(content).hexdigest()
    paid = parse_money(form.get("paid_unit_rupees", ""))
    unit_price = services.price_for(paid, markup)
    if unit_price <= 0 or paid > 2**63 - 1 or unit_price * quantity > 2**63 - 1:
        abort(400, "The ticket price exceeds the supported range.")

    ext = Path(secure_filename(proof.filename)).suffix.lower()
    if ext not in VIDEO_MIMES:
        abort(400, "Use an MP4, WebM, MOV, OGG, or AVI recording.")
    storage_key = f"private/proofs/{uuid.uuid4().hex}{ext}"
    put_private_object(storage_key, content, VIDEO_MIMES[ext])
    quote_id = uuid.uuid4()
    try:
        with SessionLocal.begin() as db:
            quote = services.submit_quote(
                db,
                ask_id=ask_uuid,
                seller_id=g.user.id,
                ticket_type=form["ticket_type"],
                quantity=quantity,
                booking_platform=form["booking_platform"],
                booking_ref=form["booking_ref"],
                delivery_format=delivery,
                paid_unit_paise=paid,
                markup_percent=markup,
                verification_code=form["verification_code"],
                masking_confirmed=masking_confirmed,
                event_time=event_time,
                quote_id=quote_id,
            )
            db.add(ProofRecording(
                quote_id=quote.id,
                storage_key=storage_key,
                sha256=digest,
                size_bytes=len(content),
                purge_after=quote.ask.event_at + timedelta(days=15),
            ))
    except IntegrityError:
        cleanup_uncommitted_upload(storage_key)
        flash("That booking reference is already quoted or this proof recording was already uploaded.", "bad")
        return redirect(url_for("new_quote", ask_id=ask_id))
    except Exception:
        cleanup_uncommitted_upload(storage_key)
        raise
    flash("Quote and masked proof submitted to the buyer!", "ok")
    return redirect(url_for("view_ask", ask_id=ask_id))


@app.get("/quotes/<quote_id>/proof")
@login_required
def view_quote_proof(quote_id):
    from flask import send_file
    quote_uuid = parse_uuid(quote_id)
    with SessionLocal() as db:
        quote = db.get(SellerQuote, quote_uuid)
        if not quote:
            abort(404)
        is_admin = g.user.role is Role.ADMIN
        is_buyer = quote.ask.buyer_id == g.user.id
        is_seller = quote.seller_id == g.user.id
        if not (is_admin or is_buyer or is_seller):
            abort(403)
        recording = next((r for r in quote.recordings if not r.purged_at), None)
        if not recording:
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


@app.post("/quotes/<quote_id>/reject")
@login_required
def reject_quote(quote_id):
    quote_uuid = parse_uuid(quote_id)
    reason = request.form.get("reason", "").strip() or None
    with SessionLocal.begin() as db:
        quote = db.get(SellerQuote, quote_uuid)
        if not quote:
            abort(404)
        ask_id = quote.ask_id
        services.reject_quote(db, quote_uuid, g.user.id, reason)
    flash("Quote rejected.", "ok")
    return redirect(url_for("view_ask", ask_id=ask_id))


@app.post("/quotes/<quote_id>/accept")
@login_required
def accept_quote(quote_id):
    quote_uuid = parse_uuid(quote_id)
    transfer_to = request.form.get("transfer_to", "").strip()
    delivery_address = request.form.get("delivery_address", "").strip() or None
    if len(transfer_to) < 5 or len(transfer_to) > 320:
        abort(400, "Enter your phone number or email address for ticket delivery/transfer.")
    with SessionLocal.begin() as db:
        buyer = db.get(User, g.user.id)
        order = services.accept_quote(db, quote_uuid, buyer.id, transfer_to, delivery_address)
    flash("Quote locked. The seller will confirm availability before you pay.", "ok")
    return redirect(url_for("orders"))


@app.get("/login.html")
def login():
    return render_template("login.html")


def google_callback_uri():
    callback_path = url_for("google_callback")
    if app.config["APP_ENV"] == "production":
        return f'{app.config["SITE_URL"]}{callback_path}'
    return url_for("google_callback", _external=True)


@app.get("/auth/google")
def google_login():
    if not GOOGLE_OAUTH_ENABLED:
        abort(503, "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to enable Google sign-in.")
    return oauth.google.authorize_redirect(google_callback_uri())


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
        if user.is_suspended:
            abort(403, "This account is suspended. Contact support.")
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


@app.get("/sell.html")
@login_required
def sell():
    with SessionLocal() as db:
        asks = db.scalars(
            select(BuyerAsk).where(
                BuyerAsk.status == AskStatus.OPEN,
                BuyerAsk.buyer_id != g.user.id,
            ).order_by(BuyerAsk.event_at)
        ).all()
        items = [public_ask(row) for row in asks]
    return render_template("sell.html", asks=items)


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
    flash("Seller verification and Cashfree payout details saved.", "ok")
    return redirect(request.referrer or url_for("sell"))


@app.get("/account.html")
@login_required
def account():
    with SessionLocal() as db:
        user = db.get(User, g.user.id)
        asks = db.scalars(select(BuyerAsk).where(BuyerAsk.buyer_id == user.id)
                          .order_by(BuyerAsk.created_at.desc())).all()
        quotes = db.scalars(select(SellerQuote).where(SellerQuote.seller_id == user.id)
                            .order_by(SellerQuote.created_at.desc())).all()
        ask_items = [public_ask(a) for a in asks]
        quote_items = [public_quote(q) for q in quotes]
    return render_template("account.html", user=user, asks=ask_items, quotes=quote_items, cities=INDIAN_CITIES)


@app.post("/account.html")
@login_required
def update_account():
    phone = request.form.get("phone", "").strip()
    if phone and (len(re.sub(r"\D", "", phone)) < 10 or len(phone) > 20):
        abort(400, "Enter a valid mobile number.")
    city = request.form.get("city", "").strip()
    with SessionLocal.begin() as db:
        user = db.get(User, g.user.id)
        city_is_custom = city == "__other__"
        if city_is_custom:
            city = request.form.get("other_city", "").strip()
            if not city or len(city) > 80:
                abort(400, "Enter a city name no longer than 80 characters.")
        if city and not city_is_custom and city not in INDIAN_CITIES and city != user.city:
            abort(400, "Select a city from the list.")
        next_upi = request.form.get("upi_id", "").strip()[:100] or None
        if user.cashfree_vendor_id and next_upi != user.upi_id:
            abort(400, "Contact support to change your UPI ID after Cashfree payout onboarding.")
        user.full_name = request.form.get("full_name", "").strip()[:120] or user.full_name
        user.phone = phone or None
        user.city = city[:80] or None
        user.upi_id = next_upi
        user.notify_email = request.form.get("notify_email") == "on"
        user.notify_whatsapp = request.form.get("notify_whatsapp") == "on"
    flash("Account settings saved.", "ok")
    return redirect(url_for("account"))


@app.get("/order.html")
@login_required
def orders():
    with SessionLocal() as db:
        user = db.get(User, g.user.id)
        bought = db.scalars(select(Order).where(Order.buyer_id == user.id)
                            .order_by(Order.created_at.desc())).all()
        selling = db.scalars(select(Order).join(SellerQuote).where(SellerQuote.seller_id == user.id)
                             .order_by(Order.created_at.desc())).all()
        order_ids = {row.id for row in bought + selling}
        rows = db.scalars(select(Order).where(Order.id.in_(order_ids))
                          .order_by(Order.created_at.desc())).all() if order_ids else []
        data = []
        for order in rows:
            data.append({
                "id": order.id,
                "status": order.status.value,
                "created_at": order.created_at,
                "transfer_due_at": order.transfer_due_at,
                "total_paise": order.total_paise,
                "subtotal_paise": order.subtotal_paise,
                "delivery_fee_paise": order.delivery_fee_paise,
                "buyer_fee_paise": order.buyer_fee_paise,
                "seller_fee_paise": order.seller_fee_paise,
                "buyer_fee_percent": order.buyer_fee_percent,
                "seller_fee_percent": order.seller_fee_percent,
                "seller_payout_paise": (order.payout.amount_paise if order.payout
                                        else order.subtotal_paise - order.seller_fee_paise),
                "transfer_to": order.transfer_to,
                "delivery_address": order.delivery_address,
                "is_buyer": order.buyer_id == user.id,
                "quote": public_quote(order.quote),
                "porter_booking": order.porter_booking,
                "events": list(reversed(order.events)),
                "transfer_proofs": db.scalars(select(TransferProof).where(
                    TransferProof.order_id == order.id,
                    TransferProof.uploaded_by == ProofUploader.SELLER)).all(),
            })
    return render_template("order.html", orders=data)


@app.post("/orders/<order_id>/availability")
@login_required
def confirm_order_availability(order_id):
    order_uuid = parse_uuid(order_id)
    with SessionLocal.begin() as db:
        order = locked_order(db, order_uuid)
        if g.user.id != order.quote.seller_id:
            abort(403)
        if order.status is not OrderStatus.AWAITING_AVAILABILITY:
            abort(409)
        answer = request.form.get("available")
        if answer == "yes":
            services.confirm_availability(db, order_uuid, g.user.id)
        elif answer == "no":
            services.release_deal(db, order, "Ticket no longer available.", g.user.id)
        else:
            abort(400)
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    return redirect(url_for("orders"))


@app.post("/orders/<order_id>/pay")
@login_required
def pay_order(order_id):
    order_uuid = parse_uuid(order_id)
    gateway = payment_gateway()
    with SessionLocal.begin() as db:
        order = locked_order(db, order_uuid)
        if g.user.id != order.buyer_id:
            abort(403)
        if order.status is not OrderStatus.PENDING_PAYMENT:
            abort(409)
        buyer = db.get(User, g.user.id)
        customer = {
            "customer_id": buyer.id.hex,
            "customer_name": buyer.full_name,
            "customer_email": buyer.email,
            "customer_phone": cashfree_phone(buyer.phone),
        }
        site_url = app.config["SITE_URL"]
        result = gateway.create_order(
            order.id.hex, order.total_paise, customer,
            f"{site_url}/order.html", f"{site_url}/webhooks/cashfree",
        )
        payment_session_id = (
            result.get("payment_session_id") if isinstance(result, dict) else None
        )
        if not payment_session_id:
            abort(502, "Cashfree did not return a payment session.")
    return render_template("checkout.html", payment_session_id=payment_session_id)


@app.post("/orders/<order_id>/cancel")
@login_required
def cancel_order(order_id):
    order_uuid = parse_uuid(order_id)
    with SessionLocal.begin() as db:
        order = locked_order(db, order_uuid)
        if g.user.id != order.buyer_id:
            abort(403)
        if order.status not in (
            OrderStatus.AWAITING_AVAILABILITY,
            OrderStatus.PENDING_PAYMENT,
        ):
            abort(409)
        ask_id = order.quote.ask_id
        services.release_deal(db, order, "Buyer cancelled the deal.", g.user.id)
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    if request.form.get("next") == "quotes":
        return redirect(url_for("view_ask", ask_id=ask_id))
    return redirect(url_for("orders"))


@app.post("/orders/<order_id>/porter")
@login_required
def book_porter(order_id):
    order_uuid = parse_uuid(order_id)
    pickup_address = request.form.get("pickup_address", "").strip()
    pickup_phone = request.form.get("pickup_phone", "").strip()
    if len(pickup_address) < 10:
        abort(400, "Enter a complete pickup address for Porter.")
    if len(re.sub(r"\D", "", pickup_phone)) < 10:
        abort(400, "Enter a valid 10-digit pickup phone number.")

    with SessionLocal() as db:
        order = db.get(Order, order_uuid)
        if not order or order.quote.seller_id != g.user.id:
            abort(403)
        if order.status is not OrderStatus.AWAITING_TRANSFER:
            raise services.FlowError("Order is not awaiting delivery")
        if order.quote.delivery_format is not DeliveryFormat.COURIER:
            raise services.FlowError("Porter booking is only for physical ticket delivery")
        seller_name = order.quote.seller.full_name
        buyer_name = order.buyer.full_name
        drop_phone = order.buyer.phone or order.transfer_to
        drop_address = order.delivery_address or order.transfer_to
        fee_paise = order.delivery_fee_paise

    porter_res = PorterClient().create_booking(
        request_id=order_uuid.hex,
        pickup_name=seller_name,
        pickup_phone=pickup_phone,
        pickup_address=pickup_address,
        drop_name=buyer_name,
        drop_phone=drop_phone,
        drop_address=drop_address,
        estimated_fee_paise=fee_paise,
    )
    with SessionLocal.begin() as db:
        services.book_porter_and_dispatch(
            db,
            order_id=order_uuid,
            seller_id=g.user.id,
            porter_order_id=porter_res["order_id"],
            pickup_address=pickup_address,
            pickup_phone=pickup_phone,
            tracking_url=porter_res.get("tracking_url"),
            estimated_fee_paise=fee_paise,
        )
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash(f"Porter pickup booked ({porter_res['order_id']}). Buyer notified.", "ok")
    return redirect(url_for("orders"))


@app.post("/orders/<order_id>/transferred")
@login_required
def mark_transferred(order_id):
    proof = request.files.get("proof")
    if not proof or not proof.filename:
        abort(400, "Upload transfer evidence before marking the ticket as transferred.")
    content, kind, content_type, ext = read_proof_upload(proof, 20 * 1024 * 1024)
    storage_key = f"private/transfers/{uuid.uuid4().hex}{ext}"
    put_private_object(storage_key, content, content_type)
    try:
        with SessionLocal.begin() as db:
            order_uuid = parse_uuid(order_id)
            services.mark_transferred(db, order_uuid, g.user.id)
            db.add(TransferProof(
                order_id=order_uuid,
                storage_key=storage_key,
                uploaded_by=ProofUploader.SELLER,
                kind=kind,
            ))
    except Exception:
        cleanup_uncommitted_upload(storage_key)
        raise
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash("Official transfer recorded.", "ok")
    return redirect(url_for("orders"))


@app.post("/orders/<order_id>/confirm")
@login_required
def confirm_receipt(order_id):
    order_uuid = parse_uuid(order_id)
    with SessionLocal.begin() as db:
        services.confirm_receipt(db, order_uuid, g.user.id)
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash("Venue entry confirmed! Seller payout is now queued for release.", "ok")
    return redirect(url_for("orders"))


@app.post("/orders/<order_id>/dispute")
@login_required
def dispute(order_id):
    reason = request.form.get("reason", "").strip()
    if not reason:
        abort(400, "Explain the issue.")
    video = request.files.get("entry_video")
    photo = request.files.get("entry_photo")
    if not video or not video.filename or not photo or not photo.filename:
        abort(400, "Upload both an entry-gate video and a ticket/rejection photo.")
    order_uuid = parse_uuid(order_id)
    with SessionLocal() as db:
        order = db.get(Order, order_uuid)
        if not order:
            abort(404)
        if order.buyer_id != g.user.id:
            abort(403)
        if order.status is not OrderStatus.AWAITING_CONFIRMATION:
            abort(409)

    video_data, video_kind, video_type, video_ext = read_proof_upload(
        video, 50 * 1024 * 1024, ProofKind.VIDEO
    )
    photo_data, photo_kind, photo_type, photo_ext = read_proof_upload(
        photo, 10 * 1024 * 1024, ProofKind.IMAGE
    )
    proof_keys = [
        f"private/transfers/{uuid.uuid4().hex}{video_ext}",
        f"private/transfers/{uuid.uuid4().hex}{photo_ext}",
    ]
    put_private_object(proof_keys[0], video_data, video_type)
    try:
        put_private_object(proof_keys[1], photo_data, photo_type)
    except Exception:
        cleanup_uncommitted_upload(proof_keys[0])
        raise
    try:
        with SessionLocal.begin() as db:
            services.open_dispute(db, order_uuid, g.user.id, reason[:1000])
            db.add_all([
                TransferProof(
                    order_id=order_uuid,
                    storage_key=proof_keys[0],
                    uploaded_by=ProofUploader.BUYER,
                    kind=video_kind,
                ),
                TransferProof(
                    order_id=order_uuid,
                    storage_key=proof_keys[1],
                    uploaded_by=ProofUploader.BUYER,
                    kind=photo_kind,
                ),
            ])
    except Exception:
        for key in proof_keys:
            cleanup_uncommitted_upload(key)
        raise
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash("Dispute opened. Seller payout is frozen pending review.", "ok")
    return redirect(url_for("orders"))


@app.get("/admin.html")
@admin_required
def admin():
    active_statuses = (
        OrderStatus.AWAITING_AVAILABILITY,
        OrderStatus.PENDING_PAYMENT,
        OrderStatus.AWAITING_TRANSFER,
        OrderStatus.AWAITING_CONFIRMATION,
        OrderStatus.DISPUTED,
        OrderStatus.PAYOUT_PENDING,
    )
    with SessionLocal() as db:
        payouts = db.scalars(select(Order).where(Order.status == OrderStatus.PAYOUT_PENDING)
                             .order_by(Order.created_at).limit(100)).all()
        disputes = db.scalars(select(Dispute).where(Dispute.status == DisputeStatus.OPEN)
                              .order_by(Dispute.created_at).limit(100)).all()
        payout_items = [{"id": o.id, "quote": public_quote(o.quote),
                         "seller": o.quote.seller.full_name,
                         "upi": o.payout.upi_id if o.payout else "",
                         "amount": o.payout.amount_paise if o.payout else 0,
                         "subtotal": o.subtotal_paise,
                         "delivery_fee": o.delivery_fee_paise,
                         "seller_fee": o.seller_fee_paise,
                         "buyer_fee": o.buyer_fee_paise,
                         "buyer_total": o.total_paise,
                         "seller_fee_percent": o.seller_fee_percent,
                         "buyer_fee_percent": o.buyer_fee_percent,
                         "released": o.payout.cashfree_released_at if o.payout else None}
                        for o in payouts]
        dispute_items = [{"id": d.id, "reason": d.reason, "quote": public_quote(d.order.quote),
                          "amount": d.order.total_paise,
                          "proof_id": next((r.id for r in d.order.quote.recordings if not r.purged_at), None),
                          "proofs": db.scalars(select(TransferProof).where(
                              TransferProof.order_id == d.order_id,
                              TransferProof.uploaded_by == ProofUploader.SELLER)).all(),
                          "buyer_proofs": [
                              {"order_id": proof.order_id, "id": proof.id,
                               "kind": proof.kind.value}
                              for proof in db.scalars(select(TransferProof).where(
                                  TransferProof.order_id == d.order_id,
                                  TransferProof.uploaded_by == ProofUploader.BUYER,
                              )).all()
                          ]} for d in disputes]
        orders = db.scalars(
            select(Order).order_by(Order.created_at.desc()).limit(100)
        ).all()
        order_items = [{
            "id": order.id,
            "event": public_quote(order.quote),
            "buyer": order.buyer.full_name,
            "buyer_email": order.buyer.email,
            "seller": order.quote.seller.full_name,
            "status": order.status.value,
            "total": order.total_paise,
            "payment_status": order.payment.status.value if order.payment else "not paid",
            "payout_status": order.payout.status.value if order.payout else "not queued",
            "created_at": order.created_at,
            "can_cancel": order.status in (
                OrderStatus.AWAITING_AVAILABILITY, OrderStatus.PENDING_PAYMENT
            ),
            "can_refund": order.status in (
                OrderStatus.AWAITING_TRANSFER, OrderStatus.AWAITING_CONFIRMATION
            ) and order.payment is not None
                and order.payment.status is PaymentStatus.HELD
                and order.payout is None,
        } for order in orders]

        users = db.scalars(select(User).order_by(User.created_at.desc()).limit(100)).all()
        active_user_ids = set()
        active_order_rows = db.execute(
            select(Order.buyer_id, SellerQuote.seller_id)
            .join(SellerQuote, Order.quote_id == SellerQuote.id)
            .where(Order.status.in_(active_statuses))
        ).all()
        for buyer_id, seller_id in active_order_rows:
            active_user_ids.add(buyer_id)
            active_user_ids.add(seller_id)
        user_items = [{
            "id": user.id,
            "name": user.full_name,
            "email": user.email,
            "phone": user.phone,
            "city": user.city,
            "role": user.role.value,
            "seller_ready": user.is_seller_ready,
            "seller_approved": user.seller_approved,
            "suspended": user.is_suspended,
            "has_active_orders": user.id in active_user_ids,
            "created_at": user.created_at,
        } for user in users]

        asks = db.scalars(
            select(BuyerAsk).where(BuyerAsk.status == AskStatus.OPEN)
            .order_by(BuyerAsk.created_at.desc()).limit(100)
        ).all()
        ask_items = [{
            **public_ask(ask),
            "buyer": ask.buyer.full_name,
            "created_at": ask.created_at,
        } for ask in asks]
        pending_quotes = db.scalars(
            select(SellerQuote).join(BuyerAsk, SellerQuote.ask_id == BuyerAsk.id)
            .where(
                SellerQuote.status == QuoteStatus.PENDING,
                BuyerAsk.status == AskStatus.OPEN,
            )
            .order_by(SellerQuote.created_at.desc()).limit(100)
        ).all()
        quote_items = [{
            **public_quote(quote),
            "buyer": quote.ask.buyer.full_name,
            "created_at": quote.created_at,
        } for quote in pending_quotes]

        payment_rows = db.scalars(
            select(Payment).order_by(Payment.created_at.desc()).limit(100)
        ).all()
        payment_items = [{
            "id": payment.id,
            "order_id": payment.order_id,
            "event": payment.order.quote.event_name,
            "buyer": payment.order.buyer.full_name,
            "provider_payment_id": payment.provider_payment_id,
            "status": payment.status.value,
            "amount": payment.amount_paise,
            "method": payment.method,
            "created_at": payment.created_at,
        } for payment in payment_rows]

        audit_logs = db.scalars(
            select(AdminAuditLog).order_by(AdminAuditLog.created_at.desc()).limit(100)
        ).all()
        audit_items = [{
            "admin": log.admin.full_name,
            "action": log.action,
            "target_type": log.target_type,
            "target_id": log.target_id,
            "reason": log.reason,
            "created_at": log.created_at,
        } for log in audit_logs]
        operational_events = db.scalars(
            select(OperationalEvent).order_by(OperationalEvent.created_at.desc()).limit(100)
        ).all()
        operational_items = [{
            "source": event.source,
            "status": event.status,
            "summary": event.summary,
            "reference": event.reference,
            "created_at": event.created_at,
        } for event in operational_events]
        counts = {
            "users": db.scalar(select(func.count()).select_from(User)) or 0,
            "orders": db.scalar(select(func.count()).select_from(Order)) or 0,
            "open_asks": db.scalar(select(func.count()).select_from(BuyerAsk).where(
                BuyerAsk.status == AskStatus.OPEN)) or 0,
            "pending_quotes": db.scalar(select(func.count()).select_from(SellerQuote).where(
                SellerQuote.status == QuoteStatus.PENDING)) or 0,
            "open_disputes": db.scalar(select(func.count()).select_from(Dispute).where(
                Dispute.status == DisputeStatus.OPEN)) or 0,
            "pending_refunds": db.scalar(select(func.count()).select_from(Payment).where(
                Payment.status == PaymentStatus.REFUND_PENDING)) or 0,
            "pending_payouts": db.scalar(select(func.count()).select_from(Order).where(
                Order.status == OrderStatus.PAYOUT_PENDING)) or 0,
        }
    return render_template(
        "admin.html",
        payouts=payout_items,
        disputes=dispute_items,
        orders=order_items,
        users=user_items,
        asks=ask_items,
        quotes=quote_items,
        payments=payment_items,
        audit_logs=audit_items,
        operational_events=operational_items,
        counts=counts,
    )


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
        is_party = order.buyer_id == g.user.id or order.quote.seller_id == g.user.id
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
                     download_name=Path(normalized_key).name,
                     as_attachment=proof.kind is ProofKind.PDF)
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


@app.post("/admin/orders/<order_id>/release")
@admin_required
def release_payout(order_id):
    reason = require_admin_confirmation()
    gateway = payment_gateway()
    order_uuid = parse_uuid(order_id)
    with SessionLocal() as db:
        order = db.get(Order, order_uuid)
        if not order or order.status is not OrderStatus.PAYOUT_PENDING or not order.payout:
            raise services.FlowError("No payout pending")
        vendor_id = order.quote.seller.cashfree_vendor_id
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
                services.audit_admin_action(
                    db, g.user.id, "payout_release_requested", "order", order_uuid, reason
                )
        send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash("Cashfree settlement released for processing. Confirm paid after checking the actual settlement in Cashfree.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/orders/<order_id>/paid")
@admin_required
def confirm_payout(order_id):
    utr = request.form.get("utr", "").strip()
    if len(utr) < 6 or len(utr) > 64:
        abort(400, "Enter the actual Cashfree settlement reference / UTR.")
    reason = require_admin_confirmation()
    with SessionLocal.begin() as db:
        order = db.get(Order, parse_uuid(order_id))
        if not order or not order.payout or not order.payout.cashfree_released_at:
            raise services.FlowError("Release the Cashfree settlement before confirming payment")
        order_uuid = order.id
        services.issue_payout(db, order_uuid, g.user.id, utr, reason)
    send_order_update_emails(order_uuid, exclude_user_id=g.user.id)
    flash("Payout marked paid.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/disputes/<dispute_id>/resolve")
@admin_required
def resolve_dispute(dispute_id):
    decision = request.form.get("decision")
    if decision not in {"refund", "seller"}:
        abort(400, "Choose a valid dispute resolution.")
    refund_buyer = decision == "refund"
    note = request.form.get("note", "").strip()
    if not note:
        abort(400, "Add a resolution note.")
    if len(note) > 1000:
        abort(400, "Resolution notes must be 1000 characters or fewer.")
    if request.form.get("confirm") != "on":
        abort(400, "Confirm this dispute resolution.")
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


@app.post("/admin/orders/<order_id>/cancel")
@admin_required
def admin_cancel_order(order_id):
    reason = require_admin_confirmation()
    order_uuid = parse_uuid(order_id)
    with SessionLocal.begin() as db:
        services.admin_cancel_order(db, order_uuid, g.user.id, reason)
    send_order_update_emails(order_uuid)
    flash("Unpaid order cancelled and ask reopened.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/orders/<order_id>/refund")
@admin_required
def admin_refund_order(order_id):
    reason = require_admin_confirmation()
    order_uuid = parse_uuid(order_id)
    with SessionLocal.begin() as db:
        services.admin_refund_order(db, order_uuid, g.user.id, reason)
    send_order_update_emails(order_uuid)
    flash("Buyer refund queued for Cashfree processing.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/users/<user_id>/seller-access")
@admin_required
def admin_update_seller_access(user_id):
    reason = require_admin_confirmation()
    action = request.form.get("action")
    if action not in {"approve", "revoke"}:
        abort(400, "Choose approve or revoke.")
    with SessionLocal.begin() as db:
        services.admin_approve_seller(
            db, parse_uuid(user_id), g.user.id, action == "approve", reason
        )
    flash("Seller access updated.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/users/<user_id>/suspension")
@admin_required
def admin_update_user_suspension(user_id):
    reason = require_admin_confirmation()
    action = request.form.get("action")
    if action not in {"suspend", "restore"}:
        abort(400, "Choose suspend or restore.")
    with SessionLocal.begin() as db:
        services.admin_set_user_suspension(
            db, parse_uuid(user_id), g.user.id, action == "suspend", reason
        )
    flash("User account status updated.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/asks/<ask_id>/close")
@admin_required
def admin_close_ask(ask_id):
    reason = require_admin_confirmation()
    with SessionLocal.begin() as db:
        services.admin_cancel_ask(db, parse_uuid(ask_id), g.user.id, reason)
    flash("Ask closed; pending quotes were rejected.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/quotes/<quote_id>/reject")
@admin_required
def admin_reject_quote(quote_id):
    reason = require_admin_confirmation()
    with SessionLocal.begin() as db:
        services.admin_reject_quote(db, parse_uuid(quote_id), g.user.id, reason)
    flash("Quote rejected.", "ok")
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
                services.record_operational_event(
                    db, "cashfree_webhook", "duplicate",
                    "Duplicate payment notification ignored.", provider_payment_id,
                )
                return jsonify(ok=True)
            order = db.get(Order, order_id, with_for_update=True)
            if order is None:
                services.record_operational_event(
                    db, "cashfree_webhook", "unknown_order",
                    "Verified payment notification references an unknown order.",
                    provider_payment_id,
                )
                return jsonify(error="Unknown order"), 404
            if order.status is OrderStatus.PENDING_PAYMENT and order.total_paise == amount_paise:
                services.payment_succeeded(db, order_id, "cashfree", provider_payment_id,
                                           amount_paise, payment.get("payment_group") or "unknown")
                notification_needed = True
                webhook_status = "processed"
                webhook_summary = "Payment received and held for order delivery."
            elif order.payment is None:
                if order.status is OrderStatus.PENDING_PAYMENT:
                    services.release_deal(
                        db, order, "Cashfree payment amount mismatch. Refund queued."
                    )
                db.add(Payment(order_id=order.id, provider="cashfree",
                               provider_payment_id=provider_payment_id, amount_paise=amount_paise,
                               method=payment.get("payment_group") or "unknown",
                               status=PaymentStatus.REFUND_PENDING))
                db.add(services.OrderEvent(order_id=order.id,
                                           message="Late or mismatched Cashfree payment. Refund queued."))
                notification_needed = True
                webhook_status = "refund_pending"
                webhook_summary = "Late or mismatched payment queued for refund."
            else:
                late_payment = True
                webhook_status = "late_payment"
                webhook_summary = "Additional payment requires a refund attempt."
            services.record_operational_event(
                db, "cashfree_webhook", webhook_status, webhook_summary,
                provider_payment_id,
            )
        if late_payment:
            try:
                gateway.refund(order_id.hex, f"late_{provider_payment_id}", amount_paise)
            except (CashfreeError, httpx.HTTPError, ValueError):
                with SessionLocal.begin() as db:
                    services.record_operational_event(
                        db, "cashfree_webhook", "refund_failed",
                        "Late payment refund attempt failed; see application logs.",
                        provider_payment_id,
                    )
                raise
            with SessionLocal.begin() as db:
                services.record_operational_event(
                    db, "cashfree_webhook", "refund_submitted",
                    "Late payment refund submitted to Cashfree.", provider_payment_id,
                )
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
                    services.record_operational_event(
                        db, "cashfree_webhook", "refund_completed",
                        "Cashfree confirmed the refund.", payment.provider_payment_id,
                    )
                else:
                    services.record_operational_event(
                        db, "cashfree_webhook", "refund_unmatched",
                        "Refund notification did not match a pending payment.",
                        str(refund.get("cf_payment_id") or ""),
                    )
            if notification_order_id:
                send_order_update_emails(notification_order_id)
        else:
            with SessionLocal.begin() as db:
                services.record_operational_event(
                    db, "cashfree_webhook", "refund_pending",
                    "Cashfree reported a non-success refund status.",
                    str(refund.get("cf_payment_id") or ""),
                )
    else:
        with SessionLocal.begin() as db:
            services.record_operational_event(
                db, "cashfree_webhook", "ignored",
                f"Unsupported Cashfree webhook event: {str(kind or 'unknown')[:400]}",
            )
    return jsonify(ok=True)


@app.cli.command("jobs")
def run_jobs():
    """Reconcile overdue orders and process pending refunds."""
    process_payment_jobs()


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
