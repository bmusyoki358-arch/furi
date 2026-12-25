import os, re, secrets
from datetime import datetime, timezone, timedelta
from functools import wraps
from urllib.parse import urlparse
import base64, smtplib, json, hmac, hashlib, time
from email.message import EmailMessage
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

import requests
from flask import Flask, render_template, request, redirect, url_for, flash, abort, jsonify
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_migrate import Migrate
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy import or_

try:
    import stripe
except ImportError:
    stripe = None

app = Flask(__name__)

# Render may supply either postgres:// or postgresql://. This project uses
# psycopg 3, so explicitly select SQLAlchemy's psycopg 3 dialect.
def normalize_database_url(raw_url):
    url = (raw_url or "sqlite:///zuriflix.db").strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url

_database_url = normalize_database_url(os.environ.get("DATABASE_URL"))
_is_sqlite = _database_url.startswith("sqlite:")
_engine_options = {"pool_pre_ping": True}
if _is_sqlite:
    _engine_options["connect_args"] = {"check_same_thread": False, "timeout": 30}
else:
    _engine_options["pool_recycle"] = 300

app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_urlsafe(48),
    SQLALCHEMY_DATABASE_URI=_database_url,
    SQLALCHEMY_ENGINE_OPTIONS=_engine_options,
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
    SESSION_COOKIE_SAMESITE="Lax",
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)
db = SQLAlchemy(app)
csrf = CSRFProtect(app)
migrate = Migrate(app, db)
limiter = Limiter(get_remote_address, app=app, storage_uri=os.environ.get("RATELIMIT_STORAGE_URI", "memory://"), default_limits=['200 per day', '50 per hour'])

@app.context_processor
def inject_template_globals():
    return {'now_year': datetime.now(timezone.utc).year}
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please sign in to continue."
login_manager.login_message_category = "info"

PLANS = {
    "free": {"name": "Free", "price": 0, "features": ["Browse the catalogue", "Watch available embeds", "Personal watchlist"]},
    "plus": {"name": "Plus", "price": 499, "features": ["Everything in Free", "Ad-light experience", "Early access to curated collections"]},
    "premium": {"name": "Premium", "price": 999, "features": ["Everything in Plus", "Premium collections where licensed", "Priority support"]},
}

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), default="user", nullable=False)
    plan = db.Column(db.String(20), default="free", nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    email_verified = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password, method="scrypt")

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

class Media(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(180), nullable=False)
    creator = db.Column(db.String(180), default="")
    category = db.Column(db.String(30), nullable=False)  # video or music
    genre = db.Column(db.String(60), default="Featured")
    youtube_id = db.Column(db.String(20), nullable=False, unique=True)
    description = db.Column(db.String(500), default="")
    poster_url = db.Column(db.String(500), default="")
    license_note = db.Column(db.String(240), default="Embedded from YouTube; playback subject to the uploader's rights and availability.")
    is_published = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

class TVChannel(db.Model):
    """A live channel URL supplied by an operator with distribution rights."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(140), nullable=False)
    category = db.Column(db.String(60), default="General")
    stream_url = db.Column(db.String(1000), nullable=False)
    logo_url = db.Column(db.String(500), default="")
    rights_confirmed = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

class Watchlist(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    media_id = db.Column(db.Integer, db.ForeignKey("media.id"), nullable=False)
    media = db.relationship("Media")
    __table_args__ = (db.UniqueConstraint("user_id", "media_id"),)

class WatchProgress(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    media_id = db.Column(db.Integer, db.ForeignKey("media.id"), nullable=False)
    media = db.relationship("Media")
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    __table_args__ = (db.UniqueConstraint("user_id", "media_id"),)

class Subscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    plan = db.Column(db.String(20), nullable=False)
    status = db.Column(db.String(30), default="pending", nullable=False)
    provider = db.Column(db.String(30), default="stripe")
    provider_ref = db.Column(db.String(255), unique=True)
    provider_subscription_id = db.Column(db.String(255), index=True)
    provider_customer_id = db.Column(db.String(255))
    expires_at = db.Column(db.DateTime, index=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    user = db.relationship("User")

class Comment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    media_id = db.Column(db.Integer, db.ForeignKey("media.id"), nullable=False)
    body = db.Column(db.String(500), nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    user = db.relationship("User")


class MpesaPayment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    plan = db.Column(db.String(20), nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    phone = db.Column(db.String(16), nullable=False)
    merchant_request_id = db.Column(db.String(100), index=True)
    checkout_request_id = db.Column(db.String(100), unique=True, index=True)
    receipt_number = db.Column(db.String(40), unique=True)
    status = db.Column(db.String(24), default="initiated", nullable=False)
    result_description = db.Column(db.String(255), default="")
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    user = db.relationship("User")

class CreatorSubmission(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    title = db.Column(db.String(180), nullable=False)
    creator = db.Column(db.String(180), default="")
    category = db.Column(db.String(20), nullable=False)
    youtube_id = db.Column(db.String(11), nullable=False)
    description = db.Column(db.String(500), default="")
    rights_confirmed = db.Column(db.Boolean, default=False, nullable=False)
    status = db.Column(db.String(20), default="pending", nullable=False)
    admin_note = db.Column(db.String(300), default="")
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    user = db.relationship("User")


class MediaAsset(db.Model):
    """Optional first-party/licensed media delivery metadata. URLs must be HTTPS.

    The platform never extracts media from YouTube or another provider.
    Operators may attach only assets they own or are licensed to distribute.
    """
    id = db.Column(db.Integer, primary_key=True)
    media_id = db.Column(db.Integer, db.ForeignKey("media.id"), unique=True, nullable=False, index=True)
    stream_url = db.Column(db.String(1000), default="")
    download_url = db.Column(db.String(1000), default="")
    rights_confirmed = db.Column(db.Boolean, default=False, nullable=False)
    download_enabled = db.Column(db.Boolean, default=False, nullable=False)
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)
    media = db.relationship("Media", backref=db.backref("asset", uselist=False, cascade="all, delete-orphan"))


class ViewerProfile(db.Model):
    """A named viewing profile owned by an account; kids profiles are restrictive."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    name = db.Column(db.String(60), nullable=False)
    is_kids = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    owner = db.relationship("User", backref=db.backref("viewer_profiles", lazy=True, cascade="all, delete-orphan"))


class ViewingEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    profile_id = db.Column(db.Integer, db.ForeignKey("viewer_profile.id"), nullable=True, index=True)
    media_id = db.Column(db.Integer, db.ForeignKey("media.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)


class CreatorRevenue(db.Model):
    """Admin-reconciled creator revenue entries; never auto-invent earnings."""
    id = db.Column(db.Integer, primary_key=True)
    creator_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    media_id = db.Column(db.Integer, db.ForeignKey("media.id"), nullable=False, index=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    currency = db.Column(db.String(3), default="KES", nullable=False)
    period_label = db.Column(db.String(40), nullable=False)
    status = db.Column(db.String(20), default="pending", nullable=False)
    statement_ref = db.Column(db.String(120), default="")
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    creator = db.relationship("User")
    media = db.relationship("Media")


class WatchParty(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(32), unique=True, nullable=False, index=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    media_id = db.Column(db.Integer, db.ForeignKey("media.id"), nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    position_seconds = db.Column(db.Integer, default=0, nullable=False)
    is_playing = db.Column(db.Boolean, default=False, nullable=False)
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)
    media = db.relationship("Media")


class StreamDelivery(db.Model):
    """Cloudflare Stream processing record; stored separately for safe upgrades.

    A new table avoids altering the existing Media/MediaAsset schema on deployed DBs.
    """
    id = db.Column(db.Integer, primary_key=True)
    media_id = db.Column(db.Integer, db.ForeignKey("media.id"), unique=True, nullable=False, index=True)
    provider_uid = db.Column(db.String(80), unique=True, index=True, nullable=False)
    status = db.Column(db.String(30), default="awaiting_upload", nullable=False)
    pct_complete = db.Column(db.Float, default=0.0, nullable=False)
    min_plan = db.Column(db.String(20), default="free", nullable=False)
    error_text = db.Column(db.String(300), default="")
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)
    media = db.relationship("Media", backref=db.backref("stream_delivery", uselist=False, cascade="all, delete-orphan"))


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))

def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*args, **kwargs):
        if current_user.role != "admin":
            abort(403)
        return fn(*args, **kwargs)
    return wrapper

def valid_youtube_id(value):
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{11}", value or ""))

def media_card(m):
    return {"id": m.id, "title": m.title, "creator": m.creator, "category": m.category,
            "genre": m.genre, "youtube_id": m.youtube_id,
            "poster_url": m.poster_url or f"https://i.ytimg.com/vi/{m.youtube_id}/hqdefault.jpg",
            "description": m.description}

@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = "default-src 'self' https: data:; frame-src https://www.youtube-nocookie.com https://checkout.stripe.com https://*.cloudflarestream.com; media-src https: blob:; connect-src 'self' https://*.cloudflarestream.com; worker-src 'self' blob:; script-src 'self' 'unsafe-inline' https://js.stripe.com https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com"
    return response


def token_serializer():
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="zuriflix-account-security-v1")

def send_account_email(recipient, subject, body):
    host = os.environ.get("MAIL_SERVER")
    if not host:
        app.logger.warning("Email not sent: MAIL_SERVER is not configured")
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("MAIL_DEFAULT_SENDER", os.environ.get("MAIL_USERNAME", "noreply@zuriflix.example"))
    msg["To"] = recipient
    msg.set_content(body)
    try:
        port = int(os.environ.get("MAIL_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=15) as smtp:
            smtp.starttls()
            username = os.environ.get("MAIL_USERNAME")
            password = os.environ.get("MAIL_PASSWORD")
            if username and password:
                smtp.login(username, password)
            smtp.send_message(msg)
        return True
    except Exception:
        app.logger.exception("Account email delivery failed")
        return False

def normalize_ke_phone(raw):
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("0") and len(digits) == 10:
        digits = "254" + digits[1:]
    elif digits.startswith("7") and len(digits) == 9:
        digits = "254" + digits
    if not re.fullmatch(r"254[17]\d{8}", digits):
        return None
    return digits

def mpesa_access_token():
    key, secret = os.environ.get("MPESA_CONSUMER_KEY"), os.environ.get("MPESA_CONSUMER_SECRET")
    if not key or not secret:
        raise RuntimeError("M-PESA API credentials are not configured")
    env = os.environ.get("MPESA_ENV", "sandbox").lower()
    host = "https://api.safaricom.co.ke" if env == "production" else "https://sandbox.safaricom.co.ke"
    response = requests.get(host + "/oauth/v1/generate?grant_type=client_credentials",
        auth=(key, secret), timeout=15)
    response.raise_for_status()
    return host, response.json()["access_token"]

def mpesa_timestamp():
    return datetime.now().strftime("%Y%m%d%H%M%S")

def verify_mpesa_stk_result(checkout_request_id):
    """Ask Daraja for the transaction status before granting paid access."""
    shortcode = os.environ.get("MPESA_SHORTCODE")
    passkey = os.environ.get("MPESA_PASSKEY")
    if not shortcode or not passkey:
        return False
    host, token = mpesa_access_token()
    stamp = mpesa_timestamp()
    password = base64.b64encode(f"{shortcode}{passkey}{stamp}".encode()).decode()
    response = requests.post(host + "/mpesa/stkpushquery/v1/query",
        json={"BusinessShortCode": shortcode, "Password": password, "Timestamp": stamp,
              "CheckoutRequestID": checkout_request_id},
        headers={"Authorization": f"Bearer {token}"}, timeout=15)
    response.raise_for_status()
    result = response.json()
    return str(result.get("ResultCode", "")) == "0"


CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4"

def cloudflare_configured():
    return bool(os.environ.get("CLOUDFLARE_ACCOUNT_ID") and os.environ.get("CLOUDFLARE_API_TOKEN") and os.environ.get("CLOUDFLARE_STREAM_CUSTOMER_CODE"))

def cloudflare_request(method, path, **kwargs):
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not account or not token:
        raise RuntimeError("Cloudflare Stream is not configured on the server.")
    response = requests.request(method, f"{CLOUDFLARE_API_BASE}/accounts/{account}/stream/{path.lstrip('/')}",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, timeout=25, **kwargs)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("success", False):
        raise RuntimeError("Cloudflare Stream rejected the request.")
    return payload.get("result") or {}

def can_watch_delivery(delivery):
    if not current_user.is_authenticated:
        return False
    if current_user.role == "admin":
        return True
    levels = {"free": 0, "plus": 1, "premium": 2}
    return levels.get(current_user.plan, 0) >= levels.get(delivery.min_plan, 0)

def verify_cloudflare_webhook(raw_body, header, secret):
    if not header or not secret:
        return False
    parts = {key.strip(): value.strip() for piece in header.split(",") if "=" in piece for key, value in [piece.split("=", 1)]}
    timestamp, supplied = parts.get("time", ""), parts.get("sig1", "")
    if not timestamp.isdigit() or abs(int(time.time()) - int(timestamp)) > 300:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied)


# Render's free compute plan does not provide a Shell. Initialise missing
# tables automatically on the first web request, so a fresh deployment does
# not fail with "no such table: media". This only creates missing tables;
# it does NOT alter columns in an existing database (use migrations for that).
import threading
_db_init_lock = threading.Lock()

@app.before_request
def ensure_database_tables_exist():
    if app.extensions.get("zuriflix_database_initialized"):
        return None
    with _db_init_lock:
        if app.extensions.get("zuriflix_database_initialized"):
            return None
        try:
            db.create_all()
            # Add one clearly-labelled sample item so a brand-new catalogue
            # is not blank. Commercial use still requires checking its licence.
            if Media.query.count() == 0:
                db.session.add(Media(
                    title="Big Buck Bunny (Open Animation)",
                    creator="Blender Foundation",
                    category="video",
                    genre="Animation",
                    youtube_id="aqz-KE-bpKQ",
                    description=("A starter sample. Confirm the source's current "
                                 "licence and attribution terms before monetising."),
                    license_note=("Starter example only. Verify current licence "
                                  "and attribution requirements before commercial use."),
                ))
                db.session.commit()
            app.extensions["zuriflix_database_initialized"] = True
            app.logger.info("ZuriFlix database tables are ready.")
        except Exception:
            db.session.rollback()
            app.logger.exception("ZuriFlix database initialisation failed")
            # Do not mark initialisation successful; return a clear service
            # error rather than allowing routes to fail with confusing SQL errors.
            return ("ZuriFlix database is not ready. Check DATABASE_URL and the "
                    "database connection in the Render logs.", 503)
    return None

# Run schema initialisation before Flask-Login tries to load a session user;
# otherwise a stale cookie on the very first request could query a missing table.
app.before_request_funcs.setdefault(None, []).remove(ensure_database_tables_exist)
app.before_request_funcs.setdefault(None, []).insert(0, ensure_database_tables_exist)


def active_viewer_profile():
    if not current_user.is_authenticated:
        return None
    profile_id = request.args.get("profile", type=int) or request.cookies.get("zuri_profile", type=int)
    if profile_id:
        profile = ViewerProfile.query.filter_by(id=profile_id, user_id=current_user.id).first()
        if profile:
            return profile
    return ViewerProfile.query.filter_by(user_id=current_user.id).order_by(ViewerProfile.id).first()


def profile_media_query(query, profile):
    if profile and profile.is_kids:
        # Conservative allow-list: content outside these family-safe categories is hidden.
        return query.filter(db.func.lower(Media.genre).in_(["animation", "family", "kids", "children", "education", "educational"]))
    return query


@app.route("/")
def index():
    q = request.args.get("q", "").strip()[:100]
    kind = request.args.get("type", "all")
    profile = active_viewer_profile()
    query = profile_media_query(Media.query.filter_by(is_published=True), profile)
    if kind in ("video", "music"):
        query = query.filter_by(category=kind)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Media.title.ilike(like), Media.creator.ilike(like), Media.genre.ilike(like)))
    items = query.order_by(Media.created_at.desc()).limit(72).all()
    watch_ids = {w.media_id for w in Watchlist.query.filter_by(user_id=current_user.id).all()} if current_user.is_authenticated else set()
    base = profile_media_query(Media.query.filter_by(is_published=True), profile)
    movies = base.filter(Media.category == "video").order_by(Media.created_at.desc()).limit(24).all()
    music_items = base.filter(Media.category == "music").order_by(Media.created_at.desc()).limit(24).all()
    featured = base.order_by(Media.created_at.desc()).limit(12).all()
    trending_ids = [row[0] for row in db.session.query(ViewingEvent.media_id, db.func.count(ViewingEvent.id).label("plays")).join(Media, Media.id == ViewingEvent.media_id).filter(Media.is_published.is_(True)).group_by(ViewingEvent.media_id).order_by(db.desc("plays")).limit(12).all()]
    trending = Media.query.filter(Media.id.in_(trending_ids), Media.is_published.is_(True)).all() if trending_ids else []
    trending_map = {m.id: m for m in trending}
    trending = [trending_map[mid] for mid in trending_ids if mid in trending_map]
    if profile and profile.is_kids:
        trending = [m for m in trending if (m.genre or "").lower() in ("animation", "family", "kids", "children", "education", "educational")]
    recommended = []
    if current_user.is_authenticated and not q:
        seen_ids = {e.media_id for e in ViewingEvent.query.filter_by(user_id=current_user.id).all()}
        genres = [g[0] for g in db.session.query(Media.genre).join(ViewingEvent, ViewingEvent.media_id == Media.id).filter(ViewingEvent.user_id == current_user.id).distinct().limit(5).all()]
        rec_query = profile_media_query(Media.query.filter_by(is_published=True), profile)
        if genres:
            rec_query = rec_query.filter(Media.genre.in_(genres))
        if seen_ids:
            rec_query = rec_query.filter(~Media.id.in_(seen_ids))
        recommended = rec_query.order_by(Media.created_at.desc()).limit(12).all()
    if not recommended:
        recommended = featured[:8]
    return render_template("index.html", items=items, q=q, kind=kind, watch_ids=watch_ids, plans=PLANS,
                           recommended=recommended, profile=profile, movies=movies, music_items=music_items,
                           featured=featured, trending=trending)

@app.route("/tv")
def tv_channels():
    channels = TVChannel.query.filter_by(is_active=True, rights_confirmed=True).order_by(TVChannel.category, TVChannel.name).all()
    return render_template("tv.html", channels=channels, channel=None)

@app.route("/tv/<int:channel_id>")
def tv_watch(channel_id):
    channel = TVChannel.query.filter_by(id=channel_id, is_active=True, rights_confirmed=True).first_or_404()
    if not channel.stream_url.startswith("https://"):
        abort(404)
    return render_template("tv.html", channels=[], channel=channel)

@app.post("/admin/tv")
@admin_required
def admin_add_tv_channel():
    name = request.form.get("name", "").strip()[:140]
    category = request.form.get("category", "General").strip()[:60] or "General"
    stream_url = request.form.get("stream_url", "").strip()[:1000]
    logo_url = request.form.get("logo_url", "").strip()[:500]
    confirmed = request.form.get("rights_confirmed") == "yes"
    if not name or not stream_url.startswith("https://") or (logo_url and not logo_url.startswith("https://")):
        flash("Enter a channel name and valid HTTPS stream URL (and HTTPS logo URL if used).", "error")
    elif not confirmed:
        flash("Confirm that you have permission to retransmit this channel.", "error")
    else:
        db.session.add(TVChannel(name=name, category=category, stream_url=stream_url, logo_url=logo_url, rights_confirmed=True))
        db.session.commit()
        flash("Licensed TV channel added.", "success")
    return redirect(url_for("admin_dashboard"))

@app.post("/admin/tv/<int:channel_id>/toggle")
@admin_required
def admin_toggle_tv_channel(channel_id):
    channel = TVChannel.query.get_or_404(channel_id)
    channel.is_active = not channel.is_active
    db.session.commit()
    return redirect(url_for("admin_dashboard"))

@app.get("/api/media/<int:media_id>/next")
def api_media_next(media_id):
    current = Media.query.filter_by(id=media_id, is_published=True).first_or_404()
    profile = active_viewer_profile()
    query = profile_media_query(Media.query.filter_by(is_published=True, category=current.category), profile)
    # Prefer another title in the same genre, then fall back to the next newest title.
    same_genre = query.filter(Media.genre == current.genre, Media.id != current.id).order_by(Media.created_at.desc()).first()
    candidate = same_genre or query.filter(Media.id != current.id).order_by(Media.created_at.desc()).first()
    if not candidate:
        return jsonify({"next": None})
    return jsonify({"next": {"id": candidate.id, "title": candidate.title,
                              "url": url_for("media_detail", media_id=candidate.id),
                              "category": candidate.category}})


@app.route("/media/<int:media_id>")
def media_detail(media_id):
    item = Media.query.filter_by(id=media_id, is_published=True).first_or_404()
    profile = active_viewer_profile()
    if profile and profile.is_kids and (item.genre or "").lower() not in ("animation", "family", "kids", "children", "education", "educational"):
        abort(404)
    if current_user.is_authenticated:
        db.session.add(ViewingEvent(user_id=current_user.id, profile_id=profile.id if profile else None, media_id=item.id))
        db.session.commit()
    comments = Comment.query.filter_by(media_id=item.id).order_by(Comment.created_at.desc()).limit(50).all()
    related_query = profile_media_query(Media.query.filter_by(is_published=True), profile).filter(Media.id != item.id)
    if item.genre:
        related_query = related_query.filter(Media.genre == item.genre)
    related = related_query.order_by(Media.created_at.desc()).limit(8).all()
    if current_user.is_authenticated:
        progress = WatchProgress.query.filter_by(user_id=current_user.id, media_id=item.id).first()
        if not progress:
            progress = WatchProgress(user_id=current_user.id, media_id=item.id)
            db.session.add(progress)
        else:
            progress.updated_at = datetime.now(timezone.utc)
        db.session.commit()
    delivery = StreamDelivery.query.filter_by(media_id=item.id).first()
    hls_url = None
    playback_error = None
    if delivery and delivery.status == "ready" and delivery.pct_complete >= 100 and item.asset and item.asset.rights_confirmed:
        if can_watch_delivery(delivery):
            try:
                token_result = cloudflare_request("POST", f"{delivery.provider_uid}/token")
                signed_token = token_result.get("token")
                customer_code = os.environ.get("CLOUDFLARE_STREAM_CUSTOMER_CODE", "").strip()
                if signed_token and customer_code:
                    hls_url = f"https://customer-{customer_code}.cloudflarestream.com/{signed_token}/manifest/video.m3u8"
                else:
                    playback_error = "The streaming provider did not return a playback token."
            except Exception:
                app.logger.exception("Cloudflare playback token request failed for media_id=%s", item.id)
                playback_error = "Secure playback is temporarily unavailable. Please try again shortly."
    return render_template("media.html", item=item, comments=comments, delivery=delivery,
                           hls_url=hls_url, playback_error=playback_error, related=related,
                           can_watch=bool(delivery and can_watch_delivery(delivery)))

@app.get("/media/<int:media_id>/download")
@login_required
def download_media(media_id):
    """Redirect to a rights-cleared, provider-hosted download URL.

    Download URLs should be short-lived signed HTTPS URLs from object storage/CDN.
    YouTube embeds are never downloadable through this endpoint.
    """
    item = Media.query.filter_by(id=media_id, is_published=True).first_or_404()
    asset = MediaAsset.query.filter_by(media_id=item.id).first()
    if not asset or not asset.rights_confirmed or not asset.download_enabled or not asset.download_url:
        abort(404)
    if current_user.plan != "premium" and current_user.role != "admin":
        flash("Downloads are available with Premium when the content licence permits them.", "warning")
        return redirect(url_for("plans"))
    parsed = urlparse(asset.download_url)
    if parsed.scheme != "https" or not parsed.netloc:
        app.logger.error("Blocked invalid download URL for media_id=%s", item.id)
        abort(404)
    return redirect(asset.download_url, code=302)

@app.post("/admin/media/<int:media_id>/asset")
@admin_required
def admin_save_media_asset(media_id):
    item = Media.query.get_or_404(media_id)
    stream_url = request.form.get("stream_url", "").strip()[:1000]
    download_url = request.form.get("download_url", "").strip()[:1000]
    rights_confirmed = request.form.get("rights_confirmed") == "yes"
    download_enabled = request.form.get("download_enabled") == "yes"
    for label, value in (("stream", stream_url), ("download", download_url)):
        if value:
            parsed = urlparse(value)
            if parsed.scheme != "https" or not parsed.netloc:
                flash(f"The {label} URL must be a valid HTTPS URL.", "error")
                return redirect(url_for("admin_dashboard"))
    if (stream_url or download_url) and not rights_confirmed:
        flash("Confirm distribution rights before attaching stream or download files.", "error")
        return redirect(url_for("admin_dashboard"))
    asset = MediaAsset.query.filter_by(media_id=item.id).first()
    if not asset:
        asset = MediaAsset(media_id=item.id)
        db.session.add(asset)
    asset.stream_url = stream_url
    asset.download_url = download_url
    asset.rights_confirmed = rights_confirmed
    asset.download_enabled = bool(download_enabled and download_url and rights_confirmed)
    db.session.commit()
    flash("Licensed media delivery settings saved.", "success")
    return redirect(url_for("admin_dashboard"))

@app.post("/admin/media/<int:media_id>/cloudflare-upload")
@admin_required
def admin_create_cloudflare_upload(media_id):
    item = Media.query.get_or_404(media_id)
    if item.category != "video":
        return jsonify(error="Cloudflare Stream upload is configured for video titles. Use an authorised audio CDN URL for music."), 400
    asset = MediaAsset.query.filter_by(media_id=item.id).first()
    if not asset or not asset.rights_confirmed:
        return jsonify(error="First save the title's distribution-rights confirmation."), 400
    if not cloudflare_configured():
        return jsonify(error="Add CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN and CLOUDFLARE_STREAM_CUSTOMER_CODE in Render Environment."), 503
    try:
        max_duration = int(request.form.get("max_duration", "7200"))
        max_duration = max(60, min(max_duration, 21600))
        min_plan = request.form.get("min_plan", "free").lower()
        if min_plan not in PLANS:
            min_plan = "free"
        result = cloudflare_request("POST", "direct_upload", json={
            "maxDurationSeconds": max_duration,
            "requireSignedURLs": True,
            "meta": {"name": item.title, "zuriflix_media_id": str(item.id)},
        })
        uid, upload_url = result.get("uid"), result.get("uploadURL")
        if not uid or not upload_url or not upload_url.startswith("https://"):
            raise RuntimeError("Cloudflare returned an invalid direct-upload response.")
        delivery = StreamDelivery.query.filter_by(media_id=item.id).first()
        if delivery:
            delivery.provider_uid = uid
            delivery.status = "awaiting_upload"
            delivery.pct_complete = 0
            delivery.min_plan = min_plan
            delivery.error_text = ""
        else:
            delivery = StreamDelivery(media_id=item.id, provider_uid=uid, status="awaiting_upload", min_plan=min_plan)
            db.session.add(delivery)
        db.session.commit()
        return jsonify(upload_url=upload_url, uid=uid, max_upload_bytes=200 * 1024 * 1024)
    except Exception as exc:
        db.session.rollback()
        app.logger.exception("Cloudflare direct upload creation failed")
        return jsonify(error=str(exc)[:240]), 502

@app.post("/webhooks/cloudflare-stream")
@csrf.exempt
def cloudflare_stream_webhook():
    secret = os.environ.get("CLOUDFLARE_STREAM_WEBHOOK_SECRET", "")
    raw = request.get_data(cache=False)
    if not verify_cloudflare_webhook(raw, request.headers.get("Webhook-Signature", ""), secret):
        abort(401)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        abort(400)
    uid = str(payload.get("uid", ""))[:80]
    delivery = StreamDelivery.query.filter_by(provider_uid=uid).first()
    if not delivery:
        return jsonify(ok=True, ignored=True)
    status = payload.get("status") or {}
    delivery.status = str(status.get("state", "processing"))[:30]
    try:
        delivery.pct_complete = float(status.get("pctComplete", 0) or 0)
    except (TypeError, ValueError):
        delivery.pct_complete = 0
    delivery.error_text = str(status.get("errReasonText", status.get("errorReasonText", "")))[:300]
    db.session.commit()
    return jsonify(ok=True)

@app.post("/media/<int:media_id>/watchlist")
@login_required
def toggle_watchlist(media_id):
    item = Media.query.get_or_404(media_id)
    row = Watchlist.query.filter_by(user_id=current_user.id, media_id=item.id).first()
    if row:
        db.session.delete(row)
        flash("Removed from your list.", "info")
    else:
        db.session.add(Watchlist(user_id=current_user.id, media_id=item.id))
        flash("Added to your list.", "success")
    db.session.commit()
    return redirect(request.referrer or url_for("index"))

@app.route("/my-list")
@login_required
def my_list():
    rows = Watchlist.query.filter_by(user_id=current_user.id).order_by(Watchlist.id.desc()).all()
    profile = active_viewer_profile()
    if profile and profile.is_kids:
        rows = [row for row in rows if row.media and (row.media.genre or "").lower() in ("animation", "family", "kids", "children", "education", "educational")]
    return render_template("list.html", rows=rows, heading="My List")

@app.route("/continue")
@login_required
def continue_watching():
    rows = WatchProgress.query.filter_by(user_id=current_user.id).order_by(WatchProgress.updated_at.desc()).limit(30).all()
    profile = active_viewer_profile()
    if profile and profile.is_kids:
        rows = [row for row in rows if row.media and (row.media.genre or "").lower() in ("animation", "family", "kids", "children", "education", "educational")]
    return render_template("list.html", rows=rows, heading="Continue Watching")

@app.route("/register", methods=["GET", "POST"])
@limiter.limit("8 per hour", methods=["POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("index"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:80]
        email = request.form.get("email", "").strip().lower()[:255]
        password = request.form.get("password", "")
        if len(name) < 2 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            flash("Enter a valid name and email address.", "error")
        elif len(password) < 12:
            flash("Use a password with at least 12 characters.", "error")
        elif User.query.filter_by(email=email).first():
            flash("An account with that email already exists.", "error")
        else:
            user = User(name=name, email=email)
            user.set_password(password)
            # Without configured SMTP, accounts can be used but the UI clearly shows email verification is unavailable.
            user.email_verified = not bool(os.environ.get("MAIL_SERVER"))
            db.session.add(user)
            db.session.commit()
            if os.environ.get("MAIL_SERVER"):
                token = token_serializer().dumps({"uid": user.id, "purpose": "verify"})
                link = url_for("verify_email", token=token, _external=True)
                if send_account_email(user.email, "Verify your ZuriFlix email", f"Welcome to ZuriFlix. Verify your email within 24 hours: {link}"):
                    flash("Account created. Check your email to verify your address before signing in.", "success")
                else:
                    flash("Account created, but verification email could not be sent. Contact support.", "warning")
                return redirect(url_for("login"))
            login_user(user)
            flash("Account created. Email verification is not enabled until SMTP is configured.", "warning")
            return redirect(url_for("index"))
    return render_template("auth.html", mode="Create account")

@app.route("/verify-email/<token>")
@limiter.limit("20 per hour")
def verify_email(token):
    try:
        data = token_serializer().loads(token, max_age=86400)
    except (BadSignature, SignatureExpired):
        flash("This verification link is invalid or expired. Request a new one.", "error")
        return redirect(url_for("login"))
    if data.get("purpose") != "verify":
        abort(400)
    user = db.session.get(User, int(data.get("uid", 0)))
    if not user:
        abort(404)
    user.email_verified = True
    db.session.commit()
    flash("Email verified. You can now sign in.", "success")
    return redirect(url_for("login"))

@app.route("/resend-verification", methods=["GET", "POST"])
@limiter.limit("4 per hour", methods=["POST"])
def resend_verification():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        user = User.query.filter_by(email=email, is_active=True, email_verified=False).first()
        if user and os.environ.get("MAIL_SERVER"):
            token = token_serializer().dumps({"uid": user.id, "purpose": "verify"})
            link = url_for("verify_email", token=token, _external=True)
            send_account_email(user.email, "Verify your ZuriFlix email", f"Verify your email within 24 hours: {link}")
        flash("If the account needs verification, a new link will be sent.", "info")
        return redirect(url_for("login"))
    return render_template("auth.html", mode="Resend verification")

@app.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5 per hour", methods=["POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        user = User.query.filter_by(email=email, is_active=True).first()
        if user and os.environ.get("MAIL_SERVER"):
            token = token_serializer().dumps({"uid": user.id, "purpose": "reset"})
            link = url_for("reset_password", token=token, _external=True)
            send_account_email(user.email, "Reset your ZuriFlix password", f"Use this one-time link within 30 minutes: {link}")
        flash("If that account exists, a password reset link will be sent.", "info")
        return redirect(url_for("login"))
    return render_template("auth.html", mode="Reset password")

@app.route("/reset-password/<token>", methods=["GET", "POST"])
@limiter.limit("5 per hour", methods=["POST"])
def reset_password(token):
    try:
        data = token_serializer().loads(token, max_age=1800)
    except (BadSignature, SignatureExpired):
        flash("This password reset link is invalid or expired.", "error")
        return redirect(url_for("forgot_password"))
    if data.get("purpose") != "reset":
        abort(400)
    user = db.session.get(User, int(data.get("uid", 0)))
    if not user:
        abort(404)
    if request.method == "POST":
        password = request.form.get("password", "")
        if len(password) < 12:
            flash("Use a password with at least 12 characters.", "error")
        else:
            user.set_password(password)
            db.session.commit()
            flash("Password updated. Please sign in.", "success")
            return redirect(url_for("login"))
    return render_template("auth.html", mode="Choose new password")

@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("index"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email, is_active=True).first()
        if user and user.check_password(password) and (user.email_verified or not os.environ.get("MAIL_SERVER")):
            login_user(user, remember=bool(request.form.get("remember")))
            next_url = request.args.get("next", "")
            # Only allow local relative redirects; reject scheme/host based open redirects.
            if next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            return redirect(url_for("index"))
        flash("Email/password is incorrect, or your email has not been verified.", "error")
    return render_template("auth.html", mode="Sign in")

@app.post("/logout")
@login_required
def logout():
    logout_user()
    flash("You have signed out.", "info")
    return redirect(url_for("index"))

@app.post("/media/<int:media_id>/comment")
@login_required
def add_comment(media_id):
    Media.query.get_or_404(media_id)
    body = request.form.get("body", "").strip()
    if not body or len(body) > 500:
        flash("Comments must be between 1 and 500 characters.", "error")
    else:
        db.session.add(Comment(user_id=current_user.id, media_id=media_id, body=body))
        db.session.commit()
    return redirect(url_for("media_detail", media_id=media_id))

@app.route("/api/search")
def api_search():
    """Combined catalogue + embeddable YouTube search for live autocomplete."""
    q = request.args.get("q", "").strip()[:100]
    kind = request.args.get("type", "all")
    if len(q) < 2:
        return jsonify({"items": [], "message": "Enter at least two characters."})

    profile = active_viewer_profile()
    local_query = profile_media_query(Media.query.filter_by(is_published=True), profile)
    if kind in ("video", "music"):
        local_query = local_query.filter_by(category=kind)
    like = f"%{q}%"
    local_query = local_query.filter(or_(Media.title.ilike(like), Media.creator.ilike(like), Media.genre.ilike(like)))
    results = [{**media_card(m), "source": "catalogue", "play_url": url_for("media_detail", media_id=m.id)}
               for m in local_query.order_by(Media.created_at.desc()).limit(8).all()]

    key = os.environ.get("YOUTUBE_API_KEY")
    if key and not (profile and profile.is_kids):
        try:
            params = {"part": "snippet", "q": q, "type": "video", "videoEmbeddable": "true",
                      "safeSearch": "strict", "maxResults": 8, "regionCode": "KE", "key": key}
            if kind == "music":
                params["videoCategoryId"] = "10"
            response = requests.get("https://www.googleapis.com/youtube/v3/search", params=params, timeout=10)
            response.raise_for_status()
            for entry in response.json().get("items", []):
                vid = entry.get("id", {}).get("videoId")
                snippet = entry.get("snippet", {})
                if valid_youtube_id(vid):
                    results.append({"youtube_id": vid, "title": snippet.get("title", "Untitled"),
                        "creator": snippet.get("channelTitle", ""), "category": "music" if kind == "music" else "video",
                        "poster_url": snippet.get("thumbnails", {}).get("high", {}).get("url", f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"),
                        "description": snippet.get("description", "")[:300], "source": "youtube",
                        "embed_url": f"https://www.youtube-nocookie.com/embed/{vid}?autoplay=1&rel=0"})
        except requests.RequestException:
            app.logger.warning("YouTube search request failed", exc_info=True)

    return jsonify({"items": results[:16], "message": "" if results else "No matching titles found."})

@app.route("/profiles", methods=["GET", "POST"])
@login_required
def profiles():
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:60]
        is_kids = request.form.get("is_kids") == "yes"
        if not name:
            flash("Enter a profile name.", "error")
        elif ViewerProfile.query.filter_by(user_id=current_user.id).count() >= 6:
            flash("Each account can have up to six profiles.", "error")
        else:
            profile = ViewerProfile(user_id=current_user.id, name=name, is_kids=is_kids)
            db.session.add(profile); db.session.commit()
            resp = redirect(url_for("profiles")); resp.set_cookie("zuri_profile", str(profile.id), httponly=True, samesite="Lax", secure=app.config["SESSION_COOKIE_SECURE"]); return resp
    profiles = ViewerProfile.query.filter_by(user_id=current_user.id).order_by(ViewerProfile.id).all()
    return render_template("profiles.html", profiles=profiles)


@app.post("/profiles/<int:profile_id>/select")
@login_required
def select_profile(profile_id):
    profile = ViewerProfile.query.filter_by(id=profile_id, user_id=current_user.id).first_or_404()
    response = redirect(url_for("index"))
    response.set_cookie("zuri_profile", str(profile.id), httponly=True, samesite="Lax", secure=app.config["SESSION_COOKIE_SECURE"], max_age=60*60*24*365)
    flash("Active profile changed.", "success")
    return response


@app.post("/profiles/<int:profile_id>/delete")
@login_required
def delete_profile(profile_id):
    profile = ViewerProfile.query.filter_by(id=profile_id, user_id=current_user.id).first_or_404()
    db.session.delete(profile); db.session.commit()
    response = redirect(url_for("profiles")); response.delete_cookie("zuri_profile"); return response


@app.route("/creator/analytics")
@login_required
def creator_analytics():
    submissions = CreatorSubmission.query.filter_by(user_id=current_user.id).all()
    ids = [m.id for m in Media.query.filter(Media.title.in_([x.title for x in submissions])).all()] if submissions else []
    views = ViewingEvent.query.filter(ViewingEvent.media_id.in_(ids)).count() if ids else 0
    ledger = CreatorRevenue.query.filter_by(creator_user_id=current_user.id).order_by(CreatorRevenue.created_at.desc()).all()
    paid_total = sum((row.amount for row in ledger if row.status == "paid"), start=0)
    return render_template("creator_analytics.html", submissions=submissions, views=views, titles=len(ids), ledger=ledger, paid_total=paid_total)


@app.route("/admin/creator-revenue", methods=["GET", "POST"])
@admin_required
def admin_creator_revenue():
    if request.method == "POST":
        try:
            creator_id = int(request.form.get("creator_user_id", "0"))
            media_id = int(request.form.get("media_id", "0"))
            amount = __import__("decimal").Decimal(request.form.get("amount", "0"))
        except Exception:
            flash("Enter valid creator, title and amount values.", "error")
            return redirect(url_for("admin_creator_revenue"))
        creator = db.session.get(User, creator_id)
        media = db.session.get(Media, media_id)
        currency = request.form.get("currency", "KES").upper()
        period = request.form.get("period_label", "").strip()[:40]
        status = request.form.get("status", "pending")
        if not creator or not media or amount < 0 or currency not in ("KES", "USD", "EUR", "GBP") or not period or status not in ("pending", "approved", "paid"):
            flash("Check the creator, title, amount, currency, period and status.", "error")
        else:
            db.session.add(CreatorRevenue(creator_user_id=creator.id, media_id=media.id, amount=amount,
                currency=currency, period_label=period, status=status,
                statement_ref=request.form.get("statement_ref", "").strip()[:120]))
            db.session.commit()
            flash("Creator revenue statement entry recorded.", "success")
        return redirect(url_for("admin_creator_revenue"))
    entries = CreatorRevenue.query.order_by(CreatorRevenue.created_at.desc()).limit(200).all()
    users = User.query.order_by(User.name).all()
    media = Media.query.order_by(Media.title).all()
    return render_template("creator_revenue_admin.html", entries=entries, users=users, media=media)


@app.route("/party/create/<int:media_id>", methods=["POST"])
@login_required
def create_watch_party(media_id):
    item = Media.query.filter_by(id=media_id, is_published=True).first_or_404()
    code = secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:16]
    party = WatchParty(code=code, owner_id=current_user.id, media_id=item.id)
    db.session.add(party); db.session.commit()
    return redirect(url_for("watch_party", code=code))


@app.route("/party/<code>")
@login_required
def watch_party(code):
    party = WatchParty.query.filter_by(code=code, is_active=True).first_or_404()
    item = Media.query.filter_by(id=party.media_id, is_published=True).first_or_404()
    return render_template("party.html", party=party, item=item)


@app.get("/api/party/<code>/state")
@login_required
def party_state(code):
    party = WatchParty.query.filter_by(code=code, is_active=True).first_or_404()
    return jsonify({"position": party.position_seconds, "playing": party.is_playing, "updated_at": party.updated_at.isoformat()})


@app.post("/api/party/<code>/state")
@login_required
@limiter.limit("30 per minute")
def party_update(code):
    party = WatchParty.query.filter_by(code=code, is_active=True).first_or_404()
    if party.owner_id != current_user.id:
        abort(403)
    data = request.get_json(silent=True) or {}
    party.position_seconds = max(0, min(int(data.get("position", 0)), 86400))
    party.is_playing = bool(data.get("playing", False))
    db.session.commit()
    return jsonify({"ok": True})


@app.post("/party/<code>/close")
@login_required
def close_watch_party(code):
    party = WatchParty.query.filter_by(code=code, owner_id=current_user.id).first_or_404()
    party.is_active = False; db.session.commit()
    return redirect(url_for("media_detail", media_id=party.media_id))


@app.route("/tv-app")
def tv_app():
    channels = TVChannel.query.filter_by(is_active=True, rights_confirmed=True).order_by(TVChannel.category, TVChannel.name).all()
    return render_template("tv_app.html", channels=channels)


@app.get("/manifest.webmanifest")
def pwa_manifest():
    return jsonify({"name":"ZuriFlix","short_name":"ZuriFlix","start_url":"/tv-app","display":"standalone","background_color":"#09090d","theme_color":"#ed174c","icons":[]})


@app.route("/plans")
def plans():
    return render_template("plans.html", plans=PLANS)

@app.post("/subscribe/<plan>")
@login_required
def subscribe(plan):
    if plan not in ("plus", "premium"):
        abort(400)
    price_id = os.environ.get("STRIPE_PRICE_" + plan.upper())
    secret = os.environ.get("STRIPE_SECRET_KEY")
    if not (stripe and secret and price_id):
        flash("Online checkout is not configured yet. Ask the site administrator to finish payment setup.", "warning")
        return redirect(url_for("plans"))
    stripe.api_key = secret
    try:
        session = stripe.checkout.Session.create(
            mode="subscription",
            line_items=[{"price": price_id, "quantity": 1}],
            customer_email=current_user.email,
            client_reference_id=str(current_user.id),
            success_url=url_for("payment_success", _external=True) + "?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=url_for("plans", _external=True),
            metadata={"user_id": str(current_user.id), "plan": plan},
        )
        db.session.add(Subscription(user_id=current_user.id, plan=plan, status="pending", provider_ref=session.id))
        db.session.commit()
        return redirect(session.url, code=303)
    except Exception:
        app.logger.exception("Stripe checkout creation failed")
        flash("Could not start checkout. Please try again later.", "error")
        return redirect(url_for("plans"))

@app.route("/payment/success")
@login_required
def payment_success():
    flash("Payment is being confirmed. Your plan will update after the secure payment webhook is received.", "info")
    return redirect(url_for("index"))

@app.post("/stripe/webhook")
@csrf.exempt
def stripe_webhook():
    if not stripe or not os.environ.get("STRIPE_WEBHOOK_SECRET"):
        return "Webhook is not configured", 503
    try:
        event = stripe.Webhook.construct_event(request.data, request.headers.get("Stripe-Signature", ""),
                                               os.environ["STRIPE_WEBHOOK_SECRET"])
    except Exception:
        return "Invalid webhook", 400
    if event["type"] == "checkout.session.completed":
        obj = event["data"]["object"]
        user_id = (obj.get("metadata") or {}).get("user_id") or obj.get("client_reference_id")
        plan = (obj.get("metadata") or {}).get("plan")
        if user_id and plan in ("plus", "premium"):
            user = db.session.get(User, int(user_id))
            if user:
                user.plan = plan
                sub = Subscription.query.filter_by(provider_ref=obj.get("id")).first()
                if sub:
                    sub.status = "active"
                    sub.provider_subscription_id = obj.get("subscription")
                    sub.provider_customer_id = obj.get("customer")
                db.session.commit()
    elif event["type"] in ("customer.subscription.deleted", "customer.subscription.updated"):
        obj = event["data"]["object"]
        sub = Subscription.query.filter_by(provider_subscription_id=obj.get("id")).first()
        if sub:
            state = obj.get("status", "inactive")
            sub.status = state
            if sub.user:
                sub.user.plan = sub.plan if state in ("active", "trialing") else "free"
            db.session.commit()
    elif event["type"] == "invoice.payment_failed":
        obj = event["data"]["object"]
        sub = Subscription.query.filter_by(provider_subscription_id=obj.get("subscription")).first()
        if sub:
            sub.status = "past_due"
            if sub.user:
                sub.user.plan = "free"
            db.session.commit()
    return "", 200


@app.post("/subscribe-mpesa/<plan>")
@login_required
@limiter.limit("4 per hour", methods=["POST"])
def subscribe_mpesa(plan):
    if plan not in ("plus", "premium"):
        abort(400)
    phone = normalize_ke_phone(request.form.get("phone", ""))
    if not phone:
        flash("Enter a valid Kenyan Safaricom-compatible phone number, e.g. 07XXXXXXXX.", "error")
        return redirect(url_for("plans"))
    shortcode = os.environ.get("MPESA_SHORTCODE")
    passkey = os.environ.get("MPESA_PASSKEY")
    callback = os.environ.get("MPESA_CALLBACK_URL")
    amount = int(PLANS[plan]["price"])
    if not (shortcode and passkey and callback):
        flash("M-PESA is not configured yet. The administrator must add Daraja credentials and a public HTTPS callback URL.", "warning")
        return redirect(url_for("plans"))
    try:
        host, token = mpesa_access_token()
        stamp = mpesa_timestamp()
        password = base64.b64encode(f"{shortcode}{passkey}{stamp}".encode()).decode()
        payload = {"BusinessShortCode": shortcode, "Password": password, "Timestamp": stamp,
            "TransactionType": os.environ.get("MPESA_TRANSACTION_TYPE", "CustomerPayBillOnline"),
            "Amount": amount, "PartyA": phone, "PartyB": shortcode, "PhoneNumber": phone,
            "CallBackURL": callback, "AccountReference": f"ZURI-{current_user.id}-{plan.upper()}",
            "TransactionDesc": f"ZuriFlix {plan.title()} subscription"}
        response = requests.post(host + "/mpesa/stkpush/v1/processrequest",
            json=payload, headers={"Authorization": f"Bearer {token}"}, timeout=20)
        response.raise_for_status()
        result = response.json()
        if result.get("ResponseCode") != "0" or not result.get("CheckoutRequestID"):
            app.logger.warning("Daraja STK rejected: %s", result.get("ResponseDescription", "unknown"))
            flash("M-PESA could not start the payment. Check the number and try again.", "error")
        else:
            payment = MpesaPayment(user_id=current_user.id, plan=plan, amount=amount, phone=phone,
                merchant_request_id=result.get("MerchantRequestID"), checkout_request_id=result["CheckoutRequestID"])
            db.session.add(payment)
            db.session.commit()
            flash("STK push sent. Complete the prompt on your phone; your plan updates only after Daraja confirms payment.", "success")
    except Exception:
        app.logger.exception("M-PESA STK request failed")
        flash("M-PESA payment service is temporarily unavailable.", "error")
    return redirect(url_for("plans"))

@app.post("/mpesa/callback")
@csrf.exempt
def mpesa_callback():
    payload = request.get_json(silent=True) or {}
    callback = (payload.get("Body") or {}).get("stkCallback") or {}
    checkout_id = callback.get("CheckoutRequestID")
    if not checkout_id:
        return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"}), 200
    payment = MpesaPayment.query.filter_by(checkout_request_id=checkout_id).first()
    if not payment:
        app.logger.warning("Unknown M-PESA callback checkout id")
        return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"}), 200
    result_code = str(callback.get("ResultCode", ""))
    if payment.status in ("paid", "failed"):
        return jsonify({"ResultCode": 0, "ResultDesc": "Already processed"}), 200
    payment.result_description = (callback.get("ResultDesc") or "")[:255]
    if result_code == "0":
        metadata = (callback.get("CallbackMetadata") or {}).get("Item", [])
        values = {item.get("Name"): item.get("Value") for item in metadata if isinstance(item, dict)}
        receipt = str(values.get("MpesaReceiptNumber", ""))
        paid_amount = values.get("Amount")
        if not receipt or int(float(paid_amount or 0)) != payment.amount:
            payment.status = "review"
            app.logger.error("M-PESA callback amount/receipt mismatch for payment %s", payment.id)
        else:
            try:
                confirmed_by_daraja = verify_mpesa_stk_result(checkout_id)
            except Exception:
                app.logger.exception("Could not independently verify M-PESA STK transaction")
                confirmed_by_daraja = False
            if not confirmed_by_daraja:
                payment.status = "review"
                app.logger.error("M-PESA callback awaiting independent Daraja verification for payment %s", payment.id)
            else:
                payment.status = "paid"
                payment.receipt_number = receipt
                payment.user.plan = payment.plan
                db.session.add(Subscription(user_id=payment.user_id, plan=payment.plan, status="active",
                    provider="mpesa", provider_ref=f"mpesa:{receipt}",
                    expires_at=datetime.now(timezone.utc) + timedelta(days=30)))
    else:
        payment.status = "failed"
    db.session.commit()
    return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"}), 200

@app.route("/creator", methods=["GET", "POST"])
@login_required
def creator_portal():
    if request.method == "POST":
        title = request.form.get("title", "").strip()[:180]
        category = request.form.get("category", "video")
        video_id = request.form.get("youtube_id", "").strip()
        rights = request.form.get("rights_confirmed") == "yes"
        if not title or category not in ("video", "music") or not valid_youtube_id(video_id) or not rights:
            flash("Complete the form and confirm you own or control the distribution rights.", "error")
        elif CreatorSubmission.query.filter_by(youtube_id=video_id, status="pending").first():
            flash("This video already has a pending review.", "warning")
        else:
            db.session.add(CreatorSubmission(user_id=current_user.id, title=title,
                creator=request.form.get("creator", "").strip()[:180], category=category,
                youtube_id=video_id, description=request.form.get("description", "").strip()[:500],
                rights_confirmed=True))
            db.session.commit()
            flash("Submission received for rights and quality review.", "success")
    submissions = CreatorSubmission.query.filter_by(user_id=current_user.id).order_by(CreatorSubmission.created_at.desc()).all()
    return render_template("creator.html", submissions=submissions)

@app.post("/admin/submissions/<int:submission_id>/<decision>")
@admin_required
def admin_review_submission(submission_id, decision):
    submission = CreatorSubmission.query.get_or_404(submission_id)
    if decision not in ("approve", "reject"):
        abort(400)
    if submission.status != "pending":
        flash("This submission has already been reviewed.", "info")
        return redirect(url_for("admin_dashboard"))
    submission.status = "approved" if decision == "approve" else "rejected"
    submission.admin_note = request.form.get("admin_note", "").strip()[:300]
    if decision == "approve" and not Media.query.filter_by(youtube_id=submission.youtube_id).first():
        db.session.add(Media(title=submission.title, creator=submission.creator, category=submission.category,
            youtube_id=submission.youtube_id, description=submission.description,
            license_note="Creator-submitted; rights attestation recorded and approved by platform administrator."))
    db.session.commit()
    flash("Submission reviewed.", "success")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin")
@admin_required
def admin_dashboard():
    return render_template("admin.html", users=User.query.order_by(User.created_at.desc()).limit(100).all(),
        media=Media.query.order_by(Media.created_at.desc()).limit(100).all(),
        subscriptions=Subscription.query.order_by(Subscription.created_at.desc()).limit(100).all(),
        total_users=User.query.count(), total_media=Media.query.count(), submissions=CreatorSubmission.query.order_by(CreatorSubmission.created_at.desc()).limit(100).all(), total_revenue=db.session.query(db.func.coalesce(db.func.sum(MpesaPayment.amount), 0)).filter_by(status="paid").scalar(), tv_channels=TVChannel.query.order_by(TVChannel.name).all())

@app.post("/admin/media")
@admin_required
def admin_add_media():
    title = request.form.get("title", "").strip()[:180]
    creator = request.form.get("creator", "").strip()[:180]
    category = request.form.get("category", "video")
    youtube_id = request.form.get("youtube_id", "").strip()
    genre = request.form.get("genre", "Featured").strip()[:60]
    description = request.form.get("description", "").strip()[:500]
    rights_confirmed = request.form.get("rights_confirmed") == "yes"
    if not title or category not in ("video", "music") or not valid_youtube_id(youtube_id):
        flash("Provide a title, valid YouTube video ID, and category.", "error")
    elif not rights_confirmed:
        flash("Confirm that you have permission to feature this content.", "error")
    elif Media.query.filter_by(youtube_id=youtube_id).first():
        flash("That video is already in the catalogue.", "error")
    else:
        db.session.add(Media(title=title, creator=creator, category=category, youtube_id=youtube_id,
                             genre=genre, description=description,
                             license_note="Admin confirmed permission to feature this YouTube embed."))
        db.session.commit()
        flash("Content added to the catalogue.", "success")
    return redirect(url_for("admin_dashboard"))

@app.post("/admin/media/<int:media_id>/toggle")
@admin_required
def admin_toggle_media(media_id):
    item = Media.query.get_or_404(media_id)
    item.is_published = not item.is_published
    db.session.commit()
    return redirect(url_for("admin_dashboard"))

@app.post("/admin/users/<int:user_id>/role")
@admin_required
def admin_user_role(user_id):
    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash("You cannot change your own administrator role here.", "warning")
    else:
        user.role = "admin" if user.role != "admin" else "user"
        db.session.commit()
    return redirect(url_for("admin_dashboard"))

@app.cli.command("init-db")
def init_db():
    """Create tables and insert a small, rights-conscious starter catalogue."""
    db.create_all()
    if Media.query.count() == 0:
        # Blender's Big Buck Bunny is a Creative Commons animation; still verify attribution/terms before commercial use.
        db.session.add(Media(title="Big Buck Bunny (Open Animation)", creator="Blender Foundation",
            category="video", genre="Animation", youtube_id="aqz-KE-bpKQ",
            description="A well-known open animation sample. Check the source's current licence and attribution requirements before commercial use.",
            license_note="Starter example only. Confirm the current licence and attribution terms before monetisation."))
        db.session.commit()
    print("Database initialized.")

@app.cli.command("expire-subscriptions")
def expire_subscriptions():
    """Downgrade expired prepaid M-PESA plans; schedule this command daily."""
    now = datetime.now(timezone.utc)
    expired = Subscription.query.filter(Subscription.provider == "mpesa", Subscription.status == "active",
                                        Subscription.expires_at.isnot(None), Subscription.expires_at <= now).all()
    for sub in expired:
        sub.status = "expired"
        other_active = Subscription.query.filter(Subscription.user_id == sub.user_id,
            Subscription.status == "active", Subscription.id != sub.id,
            or_(Subscription.expires_at.is_(None), Subscription.expires_at > now)).first()
        if not other_active and sub.user:
            sub.user.plan = "free"
    db.session.commit()
    print(f"Expired {len(expired)} M-PESA subscription(s).")

@app.cli.command("create-admin")
def create_admin():
    """Create the first administrator interactively; never ships with a default password."""
    import getpass
    db.create_all()
    email = input("Admin email: ").strip().lower()
    name = input("Admin name: ").strip()
    password = getpass.getpass("Strong password (12+ characters): ")
    if len(password) < 12 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        print("Invalid email or password too short.")
        return
    if User.query.filter_by(email=email).first():
        print("That account already exists.")
        return
    user = User(name=name, email=email, role="admin")
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    print("Administrator account created.")

if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
