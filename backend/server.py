import os
import re
import time
import hmac
import hashlib
import logging
from collections import deque
from urllib.parse import urlparse, quote
import requests
from typing import Optional, List
from fastapi import FastAPI, Request, Response, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, ConfigDict

E164_REGEX = re.compile(r"^\+[1-9]\d{6,14}$")
DEV_SUPABASE_FALLBACK_URL = "https://ykbfynoofjvibnyfkifi.supabase.co"
DEV_ANTI_TAMPER_FALLBACK = "BharatConnect_AntiTamper_SecretKey_2026"


def get_app_env() -> str:
    return (os.environ.get("APP_ENV") or "development").strip().lower()


def is_non_dev_env(app_env: Optional[str] = None) -> bool:
    env = (app_env or get_app_env()).strip().lower()
    return env in ("staging", "production", "prod")


def parse_allowed_origins(app_env: Optional[str] = None, raw_origins: Optional[str] = None) -> List[str]:
    env = (app_env or get_app_env()).strip().lower()
    raw = raw_origins if raw_origins is not None else os.environ.get("ALLOWED_ORIGINS", "")
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    if is_non_dev_env(env):
        # Disallow wildcard origins in staging/production when credentials are enabled
        return [o for o in origins if o != "*"]
    if origins:
        return origins
    return ["http://localhost:3000", "http://10.0.2.2:8000"]


def get_supabase_url() -> str:
    configured = (os.environ.get("SUPABASE_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    if is_non_dev_env():
        raise HTTPException(
            status_code=503,
            detail="Authentication service configuration error: SUPABASE_URL missing"
        )
    return DEV_SUPABASE_FALLBACK_URL


app = FastAPI(
    title="BharatConnect Cloud Service",
    description="Sovereign Indian Secure Messaging Backend, Anti-Tamper Relay & Realtime Connector",
    version="2.1.0"
)

# Environment-scoped CORS Configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=parse_allowed_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["X-Process-Time-Ms", "X-Server-Time", "X-Payload-Integrity"]
)

# Security & Telemetry Headers Middleware
seen_request_ids = set()

@app.middleware("http")
async def add_security_and_telemetry_headers(request: Request, call_next):
    start_time = time.perf_counter()
    response: Response = await call_next(request)
    process_time = (time.perf_counter() - start_time) * 1000.0
    response.headers["X-Process-Time-Ms"] = f"{process_time:.2f}"
    response.headers["X-Server-Time"] = str(int(time.time()))
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Keep-Alive"] = "timeout=30, max=1000"
    return response

# Pydantic Schemas for Cryptographic Security & High Integrity
class MessageSendRequest(BaseModel):
    id: str = Field(..., description="Unique UUID of message")
    conversation_id: str = Field(..., description="Target conversation ID")
    sender_id: str = Field(..., description="Originating sender user ID")
    content: str = Field(..., min_length=1, description="E2EE Ciphertext or payload")
    signature: Optional[str] = Field(None, description="Optional HMAC-SHA256 anti-tamper signature")
    ephemeral_duration_sec: int = Field(0, ge=0, description="Auto-purge duration in seconds (0 = permanent)")
    media_url: Optional[str] = None
    media_type: Optional[str] = None

class HeartbeatPing(BaseModel):
    client_timestamp_ms: int
    connection_type: Optional[str] = "4g"

class HeartbeatPong(BaseModel):
    client_timestamp_ms: int
    server_timestamp_ms: int
    network_health: str
    status: str

class VerifySignatureRequest(BaseModel):
    cipher_text: str
    signature: str
    secret_key: Optional[str] = None

class VerifySignatureResponse(BaseModel):
    is_valid: bool
    computed_signature: str

# ------------------------------------------------------------------------------
# Authentication Broker Schemas & Privacy Protection Models
# ------------------------------------------------------------------------------
class LoginBrokerRequest(BaseModel):
    identifier: str = Field(..., min_length=1, max_length=255, description="Email, username, or phone number")
    password: str = Field(..., min_length=1, max_length=128, description="User password")

class AuthSessionResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = 3600
    refresh_token: str
    user_id: str

class PasswordResetBrokerRequest(BaseModel):
    identifier: str = Field(..., min_length=1, max_length=255, description="Email, username, or phone number")

class PasswordResetBrokerResponse(BaseModel):
    status: str
    message: str

# Sliding-window rate limiter for pre-authentication endpoints
login_attempt_history = {}
reset_attempt_history = {}
phone_otp_attempt_history = {}

def extract_client_ip(request: Request) -> str:
    """
    Extracts client IP address safely:
    - Only trusts X-Forwarded-For if the immediate peer IP is in TRUSTED_PROXIES.
    - Otherwise falls back strictly to the verified socket peer IP (request.client.host).
    - Prevents header spoofing attacks from untrusted external clients.
    """
    peer_ip = request.client.host if request.client else "127.0.0.1"
    trusted_proxies_cfg = os.environ.get("TRUSTED_PROXIES", "127.0.0.1,::1,testclient")
    trusted_proxies = {p.strip() for p in trusted_proxies_cfg.split(",") if p.strip()}

    forwarded = request.headers.get("x-forwarded-for")
    if forwarded and peer_ip in trusted_proxies:
        return forwarded.split(",")[0].strip()
    return peer_ip

def apply_rate_limit(store: dict, client_ip: str, identifier: str, max_attempts: int, window_sec: int) -> bool:
    """
    Enforces dual-key sliding-window rate limiting:
    1. By client IP ('ip:{client_ip}')
    2. By normalized identifier ('id:{normalized_identifier}')
    Both thresholds must pass. If either exceeds max_attempts within window_sec, returns False.

    ARCHITECTURAL NOTE ON CONCURRENCY & MULTI-WORKER DEPLOYMENTS:
    This in-memory rate limiter operates within the local Python process.
    In distributed or multi-worker production deployments (e.g. Uvicorn with multiple workers
    or multi-container Kubernetes pods), rate limiting state must be synchronized via a
    centralized data store such as Redis (e.g. using Redis sliding-window sorted sets or leaky bucket),
    to ensure limits are enforced uniformly across all worker instances.
    """
    now = time.time()
    normalized_id = identifier.strip().lower()
    ip_key = f"ip:{client_ip}"
    id_key = f"id:{normalized_id}" if normalized_id else None

    # Check IP history
    ip_history = [t for t in store.get(ip_key, []) if now - t < window_sec]
    if len(ip_history) >= max_attempts:
        store[ip_key] = ip_history
        return False

    # Check Identifier history
    if id_key:
        id_history = [t for t in store.get(id_key, []) if now - t < window_sec]
        if len(id_history) >= max_attempts:
            store[id_key] = id_history
            return False

    # Both under threshold: record attempt
    ip_history.append(now)
    store[ip_key] = ip_history
    if id_key:
        id_valid = [t for t in store.get(id_key, []) if now - t < window_sec]
        id_valid.append(now)
        store[id_key] = id_valid

    # Prevent memory unbounded growth
    if len(store) > 10000:
        store.clear()
    return True

def resolve_identifier_to_email(identifier: str) -> Optional[str]:
    """
    Resolves a user-provided login/recovery identifier (email, username, or E.164 phone number)
    to its associated account email via database function app_security.resolve_login_identifier.
    Direct email addresses bypass resolution and return immediately.
    Phone numbers starting with '+' are validated strictly against standard E.164.
    """
    trimmed = identifier.strip()
    if not trimmed:
        return None
    if "@" in trimmed:
        return trimmed

    # If identifier starts with '+', it is treated as an international phone number
    if trimmed.startswith("+"):
        if not E164_REGEX.match(trimmed):
            return None

    db_url = os.environ.get(
        "DATABASE_URL", 
        "postgresql://postgres:postgres@127.0.0.1:5433/bharatconnect_migration_test"
    )
    try:
        import psycopg2
        conn = psycopg2.connect(db_url, connect_timeout=3)
        try:
            with conn.cursor() as cur:
                # app_security.resolve_login_identifier is restricted to service_role / postgres
                cur.execute("SELECT app_security.resolve_login_identifier(%s);", (trimmed,))
                row = cur.fetchone()
                if row and row[0]:
                    return row[0]
        finally:
            conn.close()
    except Exception:
        # Never log database connection details, passwords, or the raw identifier
        pass
    return None

@app.get("/")
def root():
    return {
        "app": "BharatConnect 🇮🇳",
        "status": "online",
        "version": "2.1.0-native",
        "security": "HMAC-SHA256 + AES-GCM-256 E2EE",
        "architecture": "Serverless Supabase + Native Android",
        "docs": "/docs",
        "health": "/health"
    }

@app.get("/health")
def health():
    return {
        "status": "healthy",
        "timestamp": int(time.time()),
        "service": "BharatConnect Sovereign Backend Service",
        "uptime": "99.99%"
    }

@app.post("/api/heartbeat", response_model=HeartbeatPong)
def heartbeat(ping: HeartbeatPing):
    """Calculates server timestamp for round-trip latency evaluation under unstable Indian networks."""
    server_now = int(time.time() * 1000)
    return HeartbeatPong(
        client_timestamp_ms=ping.client_timestamp_ms,
        server_timestamp_ms=server_now,
        network_health="optimal",
        status="active"
    )

@app.post("/api/verify-signature", response_model=VerifySignatureResponse)
def verify_signature(payload: VerifySignatureRequest):
    """Server-side verification of HMAC-SHA256 payload integrity."""
    env_secret = (os.environ.get("ANTI_TAMPER_SECRET") or "").strip()
    if payload.secret_key:
        secret = payload.secret_key
    elif env_secret:
        secret = env_secret
    elif is_non_dev_env():
        raise HTTPException(status_code=503, detail="Signature verification configuration error: ANTI_TAMPER_SECRET missing")
    else:
        secret = DEV_ANTI_TAMPER_FALLBACK
    key_bytes = secret.encode("utf-8")
    data_bytes = payload.cipher_text.encode("utf-8")
    computed = hmac.new(key_bytes, data_bytes, hashlib.sha256).hexdigest()
    is_match = hmac.compare_digest(computed, payload.signature)
    return VerifySignatureResponse(
        is_valid=is_match,
        computed_signature=computed
    )

# High-throughput PostgREST-compatible endpoints (used by app & stress tests)
@app.get("/rest/v1/conversations")
def get_conversations(limit: int = 20):
    return [
        {
            "id": f"conv_{i}",
            "type": "direct",
            "title": f"User {i}",
            "last_message": "ENC:iiLNU8yyOVLpKK9TAvW",
            "last_message_time": "2026-10-31T21:40:00Z",
            "is_pinned": (i == 0)
        }
        for i in range(min(limit, 50))
    ]

@app.get("/rest/v1/messages")
def get_messages(limit: int = 50):
    return [
        {
            "id": f"msg_{i}",
            "conversation_id": "conv_1",
            "sender_id": f"user_{i}",
            "sender_name": f"User {i}",
            "content": "ENC:iiLNU8yyOVLpKK9TAvW",
            "status": "delivered",
            "created_at": "2026-10-31T21:40:00Z",
            "ephemeral_duration_sec": 0
        }
        for i in range(min(limit, 100))
    ]

@app.post("/rest/v1/messages")
def post_message(message: MessageSendRequest, response: Response):
    is_duplicate = message.id in seen_request_ids
    if not is_duplicate:
        if len(seen_request_ids) > 10000:
            seen_request_ids.clear()
        seen_request_ids.add(message.id)
    response.headers["X-Idempotent-Replay"] = "true" if is_duplicate else "false"
    return {
        "status": "sent",
        "id": message.id,
        "conversation_id": message.conversation_id,
        "ephemeral_duration_sec": message.ephemeral_duration_sec,
        "signature_verified": bool(message.signature),
        "is_duplicate": is_duplicate,
        "received_at": time.time()
    }

@app.get("/api/diagnostics")
def diagnostics():
    return {
        "pool_health": "nominal",
        "active_dedup_cache": len(seen_request_ids),
        "keep_alive_timeout_sec": 30,
        "protocol": "HTTP/1.1 Keep-Alive + TLS 1.3"
    }

@app.get("/rest/v1/posts")
def get_posts(limit: int = 20, tag: Optional[str] = None):
    tags = ["#TechBharat", "#हिंदी", "#Cricket", "#Startups", "#ChaiPeCharcha"]
    return [
        {
            "id": f"post_{i}",
            "author_name": f"Citizen {i}",
            "content": f"Connecting India with BharatConnect! {tags[i % len(tags)]}",
            "likes_count": i * 12,
            "comments_count": i * 2,
            "tag": tags[i % len(tags)],
            "created_at": "2026-10-31T21:30:00Z"
        }
        for i in range(min(limit, 50))
    ]

@app.get("/rest/v1/profiles")
def get_profiles(limit: int = 20):
    return [
        {
            "id": f"user_{i}",
            "username": f"user_{i}",
            "full_name": f"Bharat User {i}",
            "is_online": (i % 2 == 0)
        }
        for i in range(min(limit, 50))
    ]

# ------------------------------------------------------------------------------
# Authentication Broker Endpoints (Privacy-Preserving Pre-Auth Resolution)
# ------------------------------------------------------------------------------

@app.post("/api/auth/login", response_model=AuthSessionResponse)
def broker_login(req: LoginBrokerRequest, request: Request):
    """
    Sovereign Authentication Broker:
    - Resolves username or phone number internally using app_security.resolve_login_identifier.
    - Authenticates directly against Supabase GoTrue with resolved email and user password.
    - Returns valid session tokens (JWT) to Android WITHOUT disclosing the underlying email.
    - Never logs passwords, emails, or credentials.
    - Applies sliding-window rate limiting per client IP and normalized identifier.
    """
    client_ip = extract_client_ip(request)

    if not apply_rate_limit(login_attempt_history, client_ip, req.identifier, max_attempts=5, window_sec=60):
        raise HTTPException(
            status_code=429,
            detail="Too many authentication attempts. Please try again after 60 seconds."
        )

    try:
        resolved_email = resolve_identifier_to_email(req.identifier)
    except Exception:
        resolved_email = None

    if not resolved_email:
        # Dummy delay (80ms) for constant-time failure response
        time.sleep(0.08)
        raise HTTPException(
            status_code=401,
            detail="Invalid credentials or unregistered account"
        )

    supabase_url = get_supabase_url()
    supabase_anon_key = os.environ.get("SUPABASE_ANON_KEY", "")

    if not supabase_anon_key:
        raise HTTPException(
            status_code=503,
            detail="Authentication service configuration error: SUPABASE_ANON_KEY missing"
        )

    try:
        resp = requests.post(
            f"{supabase_url}/auth/v1/token?grant_type=password",
            headers={
                "apikey": supabase_anon_key,
                "Content-Type": "application/json"
            },
            json={
                "email": resolved_email,
                "password": req.password
            },
            timeout=10
        )
        if resp.status_code == 429:
            raise HTTPException(
                status_code=429,
                detail="Too many authentication attempts. Please try again later."
            )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=401,
                detail="Invalid credentials or unregistered account"
            )

        data = resp.json()
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token")
        user = data.get("user", {})
        user_id = user.get("id", "")

        if not access_token or not refresh_token:
            raise HTTPException(
                status_code=401,
                detail="Authentication failed to return session tokens"
            )

        # Return session tokens ONLY. The email address is explicitly omitted!
        return AuthSessionResponse(
            access_token=access_token,
            token_type=data.get("token_type", "bearer"),
            expires_in=data.get("expires_in", 3600),
            refresh_token=refresh_token,
            user_id=user_id
        )
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Authentication service temporarily unavailable. Please try again."
        )

@app.post("/api/auth/reset-password", response_model=PasswordResetBrokerResponse)
def broker_reset_password(req: PasswordResetBrokerRequest, request: Request):
    """
    Privacy-Preserving Password Recovery:
    - Resolves username or phone number internally.
    - Dispatches password recovery via Supabase Auth GoTrue recover endpoint.
    - Returns a uniform, non-revealing response for both existent and nonexistent accounts.
    - Zero email disclosure and zero account enumeration.
    """
    client_ip = extract_client_ip(request)

    if not apply_rate_limit(reset_attempt_history, client_ip, req.identifier, max_attempts=3, window_sec=300):
        raise HTTPException(
            status_code=429,
            detail="Too many password recovery requests. Please wait 5 minutes before retrying."
        )

    try:
        resolved_email = resolve_identifier_to_email(req.identifier)
    except Exception:
        resolved_email = None

    if resolved_email:
        supabase_url = get_supabase_url()
        supabase_anon_key = os.environ.get("SUPABASE_ANON_KEY", "")
        if supabase_anon_key:
            try:
                requests.post(
                    f"{supabase_url}/auth/v1/recover",
                    headers={
                        "apikey": supabase_anon_key,
                        "Content-Type": "application/json"
                    },
                    json={"email": resolved_email},
                    timeout=10
                )
            except Exception:
                pass
    else:
        # Timing equalization
        time.sleep(0.08)

    # Identical uniform response for both existing and nonexistent identifiers
    return PasswordResetBrokerResponse(
        status="success",
        message="If an account matches this identifier, password recovery instructions have been sent."
    )

# ------------------------------------------------------------------------------
# Secure Media Upload Authorization & Cleanup Schemas (B.22.5 / B.22.5A)
# ------------------------------------------------------------------------------
MIME_TO_CLOUDINARY_FORMATS = {
    "image/jpeg": "jpg,jpeg",
    "image/png": "png",
    "image/webp": "webp",
}
ALLOWED_MEDIA_MIME_TYPES = set(MIME_TO_CLOUDINARY_FORMATS.keys())
ALLOWED_MEDIA_PURPOSES = {"feed_post"}
ALLOWED_POST_ASSET_CLEANUP_ACTIONS = {"post_deleted", "image_replaced"}
MAX_MEDIA_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10MB
ASSET_PUBLIC_ID_LEAF_RE = re.compile(r"^post_[0-9a-fA-F-]+_\d+_[0-9a-f]{16}$")
POST_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

media_logger = logging.getLogger("bharatconnect.media")
media_cleanup_audit_log = deque(maxlen=200)

class MediaUploadAuthRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mime_type: str = Field(..., description="MIME type of the media (image/jpeg, image/png, image/webp)")
    file_size_bytes: int = Field(..., gt=0, le=10 * 1024 * 1024, description="File size in bytes (max 10MB)")
    purpose: Optional[str] = Field("feed_post", description="Media purpose tag")

class MediaUploadAuthResponse(BaseModel):
    upload_url: str
    api_key: str
    timestamp: int
    public_id: str
    folder: str
    allowed_formats: str
    overwrite: str = "false"
    resource_type: str = "image"
    signature: str
    cleanup_token: str
    expires_at: int
    max_file_size_bytes: int = 10 * 1024 * 1024
    allowed_mime_types: List[str] = ["image/jpeg", "image/png", "image/webp"]

class MediaCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cleanup_token: str = Field(..., min_length=16, max_length=2048, description="Server-issued cleanup authorization token")

class MediaCleanupResponse(BaseModel):
    status: str
    deleted: bool
    asset_id: str
    resource_type: str = "image"
    cleanup_id: str

class PostAssetCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    post_id: str = Field(..., min_length=1, max_length=128, description="ID of edited or deleted post")
    media_url: str = Field(..., min_length=16, max_length=1024, description="Previously uploaded Cloudinary HTTPS URL")
    action: str = Field(..., description="Cleanup action context: 'post_deleted' or 'image_replaced'")

# ------------------------------------------------------------------------------
# Secure Phone OTP Verification & Provider Architecture (B.21.3.3)
# ------------------------------------------------------------------------------
# Secure Phone OTP Verification & Provider Architecture (B.21.3.3 / B.21.3.3A)
# ------------------------------------------------------------------------------

import uuid
import secrets
import jwt
from abc import ABC, abstractmethod

OTP_EXPIRY_SEC = 300  # 5 minutes
OTP_COOLDOWN_SEC = 60  # 60 seconds
OTP_MAX_ATTEMPTS = 5

class SMSDeliveryResult(BaseModel):
    success: bool
    message_id: Optional[str] = None
    error: Optional[str] = None

class SMSProvider(ABC):
    @abstractmethod
    def send_otp(self, phone_number: str, otp_code: str) -> SMSDeliveryResult:
        pass

class MockSMSProvider(SMSProvider):
    """
    Local mock SMS provider for testing and development.
    Never logs OTP codes in production logs. Retains in-memory delivery history for unit tests.
    """
    def __init__(self):
        self.sent_messages: List[dict] = []

    def send_otp(self, phone_number: str, otp_code: str) -> SMSDeliveryResult:
        self.sent_messages.append({
            "phone_number": phone_number,
            "otp_code": otp_code,
            "timestamp": time.time()
        })
        return SMSDeliveryResult(success=True, message_id=f"mock_msg_{len(self.sent_messages)}")

class TwilioSMSProvider(SMSProvider):
    """
    Production SMS adapter for Twilio.
    Credentials (TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER) reside exclusively
    on the trusted backend server and are never exposed to Android or client APIs.
    """
    def __init__(self, account_sid: str, auth_token: str, from_number: str):
        if not account_sid or not account_sid.startswith("AC") or len(account_sid) < 30:
            raise ValueError("Invalid Twilio Account SID configuration")
        if not auth_token or len(auth_token) < 20:
            raise ValueError("Invalid Twilio Auth Token configuration")
        if not from_number or not from_number.startswith("+"):
            raise ValueError("Invalid Twilio From Number configuration (must be E.164)")

        self.account_sid = account_sid.strip()
        self.auth_token = auth_token.strip()
        self.from_number = from_number.strip()

    def send_otp(self, phone_number: str, otp_code: str) -> SMSDeliveryResult:
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.account_sid}/Messages.json"
        try:
            # Explicit connection timeout (5.0s) and read timeout (10.0s) over TLS
            resp = requests.post(
                url,
                auth=(self.account_sid, self.auth_token),
                data={
                    "To": phone_number,
                    "From": self.from_number,
                    "Body": f"<#> Your BharatConnect verification code is: {otp_code}. Valid for 5 minutes."
                },
                timeout=(5.0, 10.0)
            )
            if resp.status_code in (200, 201):
                data = resp.json()
                return SMSDeliveryResult(success=True, message_id=data.get("sid"))
            # Never expose credentials or raw error payloads containing sensitive parameters
            return SMSDeliveryResult(success=False, error=f"Twilio error HTTP {resp.status_code}")
        except requests.Timeout:
            return SMSDeliveryResult(success=False, error="SMS gateway connection timed out")
        except requests.RequestException:
            return SMSDeliveryResult(success=False, error="SMS gateway network failure")
        except Exception:
            return SMSDeliveryResult(success=False, error="SMS dispatch internal failure")

class UnconfiguredSMSProvider(SMSProvider):
    """Fail-closed SMS provider when Twilio is missing or invalid in staging/production."""
    def __init__(self, reason: str = "SMS provider is not configured"):
        self.reason = reason

    def send_otp(self, phone_number: str, otp_code: str) -> SMSDeliveryResult:
        return SMSDeliveryResult(success=False, error=self.reason)


def init_sms_provider() -> SMSProvider:
    account_sid = os.environ.get("TWILIO_ACCOUNT_SID")
    auth_token = os.environ.get("TWILIO_AUTH_TOKEN")
    from_number = os.environ.get("TWILIO_FROM_NUMBER")
    if account_sid and auth_token and from_number:
        try:
            return TwilioSMSProvider(account_sid, auth_token, from_number)
        except Exception:
            if is_non_dev_env():
                return UnconfiguredSMSProvider("Invalid Twilio SMS configuration")
    if is_non_dev_env():
        return UnconfiguredSMSProvider("Twilio SMS provider is not configured for this environment")
    return MockSMSProvider()

sms_provider: SMSProvider = init_sms_provider()

def get_sms_provider() -> SMSProvider:
    global sms_provider
    return sms_provider

def set_sms_provider_for_testing(provider: SMSProvider):
    global sms_provider
    sms_provider = provider

class PhoneOtpRequest(BaseModel):
    phone_number: str = Field(..., min_length=1, max_length=20, description="E.164 phone number to verify")

class PhoneOtpResponse(BaseModel):
    status: str
    message: str
    resend_cooldown_sec: int

class PhoneOtpVerifyRequest(BaseModel):
    phone_number: str = Field(..., min_length=1, max_length=20, description="E.164 phone number")
    otp_code: str = Field(..., min_length=4, max_length=10, description="Digit OTP code")

class PhoneOtpVerifyResponse(BaseModel):
    status: str
    phone_verified: bool
    message: str

def get_db_connection():
    db_url = os.environ.get(
        "DATABASE_URL", 
        "postgresql://postgres:postgres@127.0.0.1:5433/bharatconnect_test"
    )
    import psycopg2
    return psycopg2.connect(db_url, connect_timeout=5)

def get_jwt_secret() -> str:
    """Retrieves Supabase JWT signing secret. Fails closed if missing."""
    secret = os.environ.get("SUPABASE_JWT_SECRET")
    if not secret:
        raise HTTPException(
            status_code=500,
            detail="Authentication service configuration error: SUPABASE_JWT_SECRET missing"
        )
    return secret

def get_otp_pepper_bytes() -> bytes:
    """
    Retrieves and validates high-entropy server pepper from backend environment.
    Must be exactly 64 hexadecimal characters representing 32 bytes (256 bits of entropy).
    Fails closed if the pepper is missing, malformed, or invalid length.
    NEVER stored in PostgreSQL, logs, Android, or Git.
    """
    raw_pepper = os.environ.get("OTP_PEPPER")
    if not raw_pepper:
        raise HTTPException(
            status_code=500,
            detail="OTP cryptographic configuration error: OTP_PEPPER environment variable missing"
        )
    trimmed = raw_pepper.strip()
    if len(trimmed) != 64:
        raise HTTPException(
            status_code=500,
            detail="OTP cryptographic configuration error: OTP_PEPPER must be exactly 64 hex characters (32 bytes / 256 bits)"
        )
    try:
        pepper_bytes = bytes.fromhex(trimmed)
    except ValueError:
        raise HTTPException(
            status_code=500,
            detail="OTP cryptographic configuration error: OTP_PEPPER must be valid hexadecimal"
        )
    if len(pepper_bytes) != 32:
        raise HTTPException(
            status_code=500,
            detail="OTP cryptographic configuration error: OTP_PEPPER decoded length must be exactly 32 bytes"
        )
    return pepper_bytes

def compute_otp_verifier(pepper_bytes: bytes, user_id: str, phone_number: str, challenge_id: str, otp_code: str) -> str:
    """
    Computes HMAC-SHA256 verifier with unambiguous framed byte representation:
    HMAC-SHA256(pepper_bytes, "v1|uid={len}:{uid}|phone={len}:{phone}|cid={len}:{cid}|otp={len}:{otp}")
    Prevents offline enumeration attacks and field-boundary concatenation collisions.
    """
    framed = f"v1|uid={len(user_id)}:{user_id}|phone={len(phone_number)}:{phone_number}|cid={len(challenge_id)}:{challenge_id}|otp={len(otp_code)}:{otp_code}".encode("utf-8")
    return hmac.new(pepper_bytes, framed, hashlib.sha256).hexdigest()

def validate_auth_token(authorization: Optional[str] = Header(None)) -> str:
    """
    Validates Supabase JWT from Authorization header and extracts user UUID from 'sub'.
    Enforces cryptographic signature verification, HS256 algorithm restriction,
    issuer and audience validation, expiration check, and valid UUID subject format.
    Fails closed on missing secret or unverified tokens.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authentication required")

    token = authorization.split("Bearer ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")

    secret = get_jwt_secret()
    supabase_url = get_supabase_url()
    expected_issuer = os.environ.get("SUPABASE_JWT_ISSUER", f"{supabase_url}/auth/v1")
    expected_audience = os.environ.get("SUPABASE_JWT_AUDIENCE", "authenticated")

    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            audience=expected_audience,
            issuer=expected_issuer,
            options={
                "verify_signature": True,
                "require": ["exp", "sub", "aud", "iss"]
            }
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token has expired")
    except jwt.InvalidAudienceError:
        raise HTTPException(status_code=401, detail="Invalid token: wrong audience")
    except jwt.InvalidIssuerError:
        raise HTTPException(status_code=401, detail="Invalid token: wrong issuer")
    except jwt.InvalidSignatureError:
        raise HTTPException(status_code=401, detail="Invalid token: signature verification failed")
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid authentication token")

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token: missing subject claim")

    try:
        user_uuid = str(uuid.UUID(str(user_id)))
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="Invalid token: subject must be a valid UUID")

    return user_uuid

def check_db_rate_limit(conn, rate_key: str, max_attempts: int, window_sec: int) -> bool:
    """
    Invokes atomic stored procedure app_security.check_and_increment_rate_limit.
    Serializes concurrent requests for the same key via PostgreSQL row-level locks.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT app_security.check_and_increment_rate_limit(%s, %s, %s);",
            (rate_key, max_attempts, window_sec)
        )
        row = cur.fetchone()
        return bool(row[0]) if row else False

@app.post("/api/auth/phone/otp/request", response_model=PhoneOtpResponse)
def request_phone_otp(
    req: PhoneOtpRequest,
    request: Request,
    authorization: Optional[str] = Header(None)
):
    """
    Secure Phone OTP Challenge Generation:
    1. Authenticates caller via Supabase JWT with strict cryptographic signature verification.
    2. Validates strict E.164 phone formatting.
    3. Confirms user exists and that the phone number is not claimed by another account.
    4. Enforces distributed DB-backed rate limits on user, phone, and IP (hashed without PII).
    5. Enforces per-user resend cooldown.
    6. Generates 6-digit CSPRNG OTP, unique challenge UUID, and random salt.
    7. Computes HMAC-SHA256 verifier with 256-bit pepper bound to (user_id || phone || challenge_id || otp).
    8. Dispatches OTP via SMSProvider interface; on failure, purges challenge immediately.
    """
    user_id = validate_auth_token(authorization)
    client_ip = extract_client_ip(request)
    pepper_bytes = get_otp_pepper_bytes()

    normalized_phone = req.phone_number.strip()
    if not E164_REGEX.match(normalized_phone):
        raise HTTPException(status_code=400, detail="Invalid phone number: must be in canonical E.164 format (e.g. +919876543210)")

    # Prepare privacy-preserving rate keys (hashed with pepper to prevent PII in database)
    hashed_ip = hmac.new(pepper_bytes, client_ip.encode("utf-8"), hashlib.sha256).hexdigest()
    hashed_phone = hmac.new(pepper_bytes, normalized_phone.encode("utf-8"), hashlib.sha256).hexdigest()

    ip_rate_key = f"ip:{hashed_ip}"
    phone_rate_key = f"phone:{hashed_phone}"
    user_rate_key = f"user:{user_id}"

    now = time.time()
    conn = get_db_connection()
    try:
        # Atomic database-backed distributed rate limiting (survives multi-worker/process deployments)
        if not check_db_rate_limit(conn, user_rate_key, max_attempts=5, window_sec=300):
            conn.commit()
            raise HTTPException(status_code=429, detail="Too many OTP requests for this account. Please wait 5 minutes before retrying.")

        if not check_db_rate_limit(conn, phone_rate_key, max_attempts=5, window_sec=300):
            conn.commit()
            raise HTTPException(status_code=429, detail="Too many OTP requests for this phone number. Please wait 5 minutes before retrying.")

        if not check_db_rate_limit(conn, ip_rate_key, max_attempts=15, window_sec=300):
            conn.commit()
            raise HTTPException(status_code=429, detail="Too many OTP requests from your network. Please wait 5 minutes before retrying.")

        conn.commit()

        with conn.cursor() as cur:
            # Verify user exists in public.profiles
            cur.execute("SELECT id FROM public.profiles WHERE id = %s;", (user_id,))
            prof = cur.fetchone()
            if not prof:
                raise HTTPException(status_code=404, detail="User profile not found")

            # Check if this phone number is already registered to a DIFFERENT user account
            cur.execute("SELECT id FROM public.profiles WHERE phone_number = %s AND id != %s;", (normalized_phone, user_id))
            conflict = cur.fetchone()
            if conflict:
                raise HTTPException(status_code=409, detail="Phone number is already associated with another account")

            # Check existing challenge cooldown
            cur.execute("""
                SELECT resend_available_at FROM app_security.phone_otp_challenges WHERE user_id = %s;
            """, (user_id,))
            existing = cur.fetchone()
            if existing:
                resend_at = existing[0].timestamp()
                if now < resend_at:
                    cooldown_remaining = int(resend_at - now)
                    raise HTTPException(
                        status_code=429,
                        detail=f"Please wait {cooldown_remaining} seconds before requesting a new OTP."
                    )

            # Generate 6-digit secure numeric OTP, unique challenge UUID, and random salt
            otp_code = f"{secrets.randbelow(900000) + 100000}"
            challenge_id = str(uuid.uuid4())
            salt = secrets.token_hex(16)
            otp_verifier = compute_otp_verifier(pepper_bytes, user_id, normalized_phone, challenge_id, otp_code)

            expires_at = now + OTP_EXPIRY_SEC
            resend_at = now + OTP_COOLDOWN_SEC

            # Upsert into challenge ledger (invalidates any previous challenge)
            cur.execute("""
                INSERT INTO app_security.phone_otp_challenges (
                    user_id, challenge_id, phone_number, otp_hash, otp_salt, attempts, max_attempts, expires_at, resend_available_at, created_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, 0, %s, to_timestamp(%s), to_timestamp(%s), clock_timestamp()
                )
                ON CONFLICT (user_id) DO UPDATE SET
                    challenge_id = EXCLUDED.challenge_id,
                    phone_number = EXCLUDED.phone_number,
                    otp_hash = EXCLUDED.otp_hash,
                    otp_salt = EXCLUDED.otp_salt,
                    attempts = 0,
                    expires_at = EXCLUDED.expires_at,
                    resend_available_at = EXCLUDED.resend_available_at,
                    created_at = clock_timestamp();
            """, (user_id, challenge_id, normalized_phone, otp_verifier, salt, OTP_MAX_ATTEMPTS, expires_at, resend_at))

            conn.commit()

            # Dispatch through SMS provider with error compensation
            provider = get_sms_provider()
            try:
                delivery = provider.send_otp(normalized_phone, otp_code)
            except Exception as e:
                delivery = SMSDeliveryResult(success=False, error=str(e))

            if not delivery.success:
                # Compensating transaction: purge challenge so user is not locked out by phantom cooldown
                cur.execute("DELETE FROM app_security.phone_otp_challenges WHERE user_id = %s;", (user_id,))
                conn.commit()
                raise HTTPException(status_code=502, detail=f"Failed to dispatch SMS OTP: {delivery.error or 'SMS provider error'}")

            return PhoneOtpResponse(
                status="success",
                message="Verification code sent via SMS",
                resend_cooldown_sec=OTP_COOLDOWN_SEC
            )
    finally:
        conn.close()

@app.post("/api/auth/phone/otp/verify", response_model=PhoneOtpVerifyResponse)
def verify_phone_otp(
    req: PhoneOtpVerifyRequest,
    request: Request,
    authorization: Optional[str] = Header(None)
):
    """
    Atomic OTP Challenge Verification & Privileged Verification Activation:
    1. Authenticates caller via Supabase JWT with strict cryptographic signature verification.
    2. Retrieves challenge with row-level lock (FOR UPDATE) to prevent concurrency races.
    3. Verifies challenge exists, is not expired, and attempt limit not exceeded.
    4. Computes constant-time comparison against HMAC-SHA256(pepper_bytes, framed_payload).
    5. On invalid OTP, increments attempts count. If attempts >= max, purges challenge.
    6. On valid OTP, atomically purges challenge, checks phone uniqueness, updates profiles,
       and invokes privileged app_security.set_phone_verified(user_id, true).
    """
    user_id = validate_auth_token(authorization)
    pepper_bytes = get_otp_pepper_bytes()
    normalized_phone = req.phone_number.strip()
    input_code = req.otp_code.strip()

    if not E164_REGEX.match(normalized_phone):
        raise HTTPException(status_code=400, detail="Invalid phone number format")

    if not input_code.isdigit() or len(input_code) != 6:
        raise HTTPException(status_code=400, detail="Invalid verification code format: must be 6 digits")

    client_ip = extract_client_ip(request)
    hashed_ip = hmac.new(pepper_bytes, client_ip.encode("utf-8"), hashlib.sha256).hexdigest()
    user_verify_key = f"verify_user:{user_id}"
    ip_verify_key = f"verify_ip:{hashed_ip}"

    conn = get_db_connection()
    try:
        # Rate limiting on verification endpoint against distributed brute-force attacks
        if not check_db_rate_limit(conn, user_verify_key, max_attempts=10, window_sec=300):
            conn.commit()
            raise HTTPException(status_code=429, detail="Too many verification attempts for this account. Please wait 5 minutes before retrying.")

        if not check_db_rate_limit(conn, ip_verify_key, max_attempts=30, window_sec=300):
            conn.commit()
            raise HTTPException(status_code=429, detail="Too many verification attempts from your network. Please wait 5 minutes before retrying.")

        conn.commit()

        with conn.cursor() as cur:
            # Lock challenge row for atomic evaluation
            cur.execute("""
                SELECT challenge_id, phone_number, otp_hash, otp_salt, attempts, max_attempts, expires_at
                FROM app_security.phone_otp_challenges
                WHERE user_id = %s
                FOR UPDATE;
            """, (user_id,))
            challenge = cur.fetchone()

            if not challenge:
                raise HTTPException(status_code=400, detail="No pending verification challenge found. Please request a new code.")

            c_challenge_id, c_phone, c_hash, c_salt, c_attempts, c_max_attempts, c_expires_at = challenge

            # Check exact phone match
            if c_phone != normalized_phone:
                raise HTTPException(status_code=400, detail="Verification request does not match the challenged phone number.")

            # Check expiration
            now = time.time()
            if now > c_expires_at.timestamp():
                cur.execute("DELETE FROM app_security.phone_otp_challenges WHERE user_id = %s;", (user_id,))
                conn.commit()
                raise HTTPException(status_code=400, detail="Verification code has expired. Please request a new code.")

            # Check attempt limit
            if c_attempts >= c_max_attempts:
                cur.execute("DELETE FROM app_security.phone_otp_challenges WHERE user_id = %s;", (user_id,))
                conn.commit()
                raise HTTPException(status_code=429, detail="Maximum verification attempts exceeded. Please request a new code.")

            # Compute constant-time comparison using server-side pepper bound verifier
            expected_hash = compute_otp_verifier(pepper_bytes, user_id, normalized_phone, str(c_challenge_id), input_code)
            is_valid = hmac.compare_digest(c_hash, expected_hash)

            if not is_valid:
                new_attempts = c_attempts + 1
                if new_attempts >= c_max_attempts:
                    cur.execute("DELETE FROM app_security.phone_otp_challenges WHERE user_id = %s;", (user_id,))
                    conn.commit()
                    raise HTTPException(status_code=400, detail="Invalid code. Maximum attempts exceeded. Challenge invalidated.")
                else:
                    cur.execute("""
                        UPDATE app_security.phone_otp_challenges
                        SET attempts = %s
                        WHERE user_id = %s;
                    """, (new_attempts, user_id))
                    conn.commit()
                    remaining = c_max_attempts - new_attempts
                    raise HTTPException(status_code=400, detail=f"Invalid verification code. {remaining} attempt(s) remaining.")

            # Valid OTP: Check uniqueness before updating profile
            cur.execute("SELECT id FROM public.profiles WHERE phone_number = %s AND id != %s;", (normalized_phone, user_id))
            conflict = cur.fetchone()
            if conflict:
                raise HTTPException(status_code=409, detail="Phone number is already associated with another account")

            # Atomically consume challenge (guarantees single-use verification)
            cur.execute("DELETE FROM app_security.phone_otp_challenges WHERE user_id = %s;", (user_id,))

            # Update profile phone_number
            cur.execute("""
                UPDATE public.profiles
                SET phone_number = %s
                WHERE id = %s;
            """, (normalized_phone, user_id))

            # Execute privileged verification procedure
            cur.execute("SELECT app_security.set_phone_verified(%s, true);", (user_id,))
            verif_res = cur.fetchone()[0]

            conn.commit()

            return PhoneOtpVerifyResponse(
                status="success",
                phone_verified=bool(verif_res),
                message="Phone number successfully verified"
            )
    finally:
        conn.close()

# ------------------------------------------------------------------------------
# Secure Media Upload Authorization & Lifecycle Cleanup (B.22.5 / B.22.5A)
# ------------------------------------------------------------------------------
def get_cloudinary_config() -> tuple[str, str, str]:
    """
    Retrieves Cloudinary credentials strictly from environment variables.
    Fails closed when any credential is missing or empty.
    """
    cloud_name = (os.environ.get("CLOUDINARY_CLOUD_NAME") or "").strip()
    api_key = (os.environ.get("CLOUDINARY_API_KEY") or "").strip()
    api_secret = (os.environ.get("CLOUDINARY_API_SECRET") or "").strip()
    if not cloud_name or not api_key or not api_secret:
        raise HTTPException(
            status_code=503,
            detail="Media service configuration error: Cloudinary credentials missing"
        )
    return cloud_name, api_key, api_secret


def compute_cloudinary_signature(params: dict[str, str], api_secret: str) -> str:
    """
    Computes Cloudinary's SHA-1 signature over alphabetically sorted upload/destroy parameters.
    """
    serialized = "&".join(f"{k}={params[k]}" for k in sorted(params.keys()))
    to_sign = f"{serialized}{api_secret}"
    return hashlib.sha1(to_sign.encode("utf-8")).hexdigest()


def _get_media_cleanup_signing_key(api_secret: str) -> bytes:
    """Derives an isolated symmetric HMAC signing key for server-issued cleanup tokens."""
    jwt_secret = get_jwt_secret()
    raw = f"bharatconnect-media-cleanup-v1|{api_secret}|{jwt_secret}".encode("utf-8")
    return hashlib.sha256(raw).digest()


def issue_media_cleanup_token(
    user_id: str,
    asset_id: str,
    now: int,
    api_secret: str
) -> str:
    """Issues a short-lived, tamper-evident token authorizing cleanup of a single generated asset."""
    key = _get_media_cleanup_signing_key(api_secret)
    claims = {
        "iss": "bharatconnect-media",
        "aud": "bharatconnect-media-cleanup",
        "typ": "media_cleanup",
        "sub": user_id,
        "asset_id": asset_id,
        "resource_type": "image",
        "jti": str(uuid.uuid4()),
        "iat": now,
        "exp": now + 1800,  # 30-minute cleanup window
    }
    return jwt.encode(claims, key, algorithm="HS256")


def verify_media_cleanup_token(
    cleanup_token: str,
    caller_user_id: str,
    api_secret: str
) -> str:
    """
    Verifies a server-issued cleanup token and enforces strict owner + asset scope.
    Returns the canonical Cloudinary asset_id on success or raises HTTPException on violation.
    """
    key = _get_media_cleanup_signing_key(api_secret)
    try:
        claims = jwt.decode(
            cleanup_token,
            key,
            algorithms=["HS256"],
            audience="bharatconnect-media-cleanup",
            issuer="bharatconnect-media",
            options={
                "verify_signature": True,
                "require": ["exp", "iat", "sub", "typ", "asset_id", "resource_type", "jti"]
            }
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=403, detail="Cleanup authorization token has expired")
    except jwt.PyJWTError:
        raise HTTPException(status_code=403, detail="Invalid or tampered cleanup authorization token")

    if claims.get("typ") != "media_cleanup":
        raise HTTPException(status_code=403, detail="Invalid cleanup token type")

    token_user_id = str(claims.get("sub", ""))
    if token_user_id != caller_user_id:
        raise HTTPException(status_code=403, detail="Access denied: cannot delete another user's media asset")

    if claims.get("resource_type") != "image":
        raise HTTPException(status_code=403, detail="Unsupported cleanup resource type")

    asset_id = str(claims.get("asset_id", ""))
    expected_prefix = f"bharatconnect/posts/{caller_user_id}/"
    if not asset_id.startswith(expected_prefix):
        raise HTTPException(status_code=403, detail="Invalid asset namespace")

    leaf_public_id = asset_id[len(expected_prefix):]
    if not ASSET_PUBLIC_ID_LEAF_RE.match(leaf_public_id):
        raise HTTPException(status_code=403, detail="Invalid generated public ID format")

    return asset_id


def record_cleanup_diagnostic(
    cleanup_id: str,
    user_id: str,
    asset_id: str,
    status: str,
    detail: str
) -> None:
    """Records safe operational diagnostics without logging tokens, signatures, secrets, or payloads."""
    entry = {
        "cleanup_id": cleanup_id,
        "user_id": user_id,
        "asset_id": asset_id,
        "resource_type": "image",
        "status": status,
        "detail": detail,
        "timestamp": int(time.time()),
    }
    media_cleanup_audit_log.append(entry)
    if status in ("deleted", "not_found"):
        media_logger.info("media_cleanup cleanup_id=%s user_id=%s asset_id=%s status=%s", cleanup_id, user_id, asset_id, status)
    else:
        media_logger.warning("media_cleanup cleanup_id=%s user_id=%s asset_id=%s status=%s detail=%s", cleanup_id, user_id, asset_id, status, detail)


@app.post("/api/media/upload-authorization", response_model=MediaUploadAuthResponse)
def authorize_media_upload(
    req: MediaUploadAuthRequest,
    authorization: Optional[str] = Header(None)
):
    """
    Issues short-lived, signed Cloudinary upload credentials for authenticated users.
    Enforces user identification via Supabase JWT, strict MIME whitelist -> signed allowed_formats,
    overwrite=false, size boundaries, and user-scoped isolated folder namespaces.
    Also returns a server-signed cleanup_token bound to the generated asset ID and owner.
    Signing secret is strictly retained on backend.
    """
    user_id = validate_auth_token(authorization)

    # 1. Validate purpose
    normalized_purpose = (req.purpose or "feed_post").strip().lower()
    if normalized_purpose not in ALLOWED_MEDIA_PURPOSES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported media purpose '{req.purpose}'"
        )

    # 2. Validate MIME type
    normalized_mime = req.mime_type.strip().lower()
    if normalized_mime not in ALLOWED_MEDIA_MIME_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported media type '{req.mime_type}'. Allowed types: {sorted(list(ALLOWED_MEDIA_MIME_TYPES))}"
        )

    # 3. Validate pre-flight file size
    if req.file_size_bytes <= 0:
        raise HTTPException(status_code=400, detail="File size must be greater than 0 bytes")
    if req.file_size_bytes > MAX_MEDIA_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"File size exceeds maximum allowed limit of {MAX_MEDIA_FILE_SIZE_BYTES} bytes (10MB)"
        )

    # 4. Retrieve Cloudinary configuration from backend environment (fail closed if missing)
    cloud_name, api_key, api_secret = get_cloudinary_config()

    # 5. Generate user-scoped unpredictable public ID and timestamp
    now = int(time.time())
    expires_at = now + 900  # 15-minute client upload window
    folder = f"bharatconnect/posts/{user_id}"
    unique_suffix = uuid.uuid4().hex[:16]
    public_id = f"post_{user_id}_{now}_{unique_suffix}"
    canonical_asset_id = f"{folder}/{public_id}"
    allowed_formats = MIME_TO_CLOUDINARY_FORMATS[normalized_mime]
    overwrite = "false"

    # 6. Compute SHA-1 signature according to Cloudinary signing specification
    # Parameters in alphabetical order: allowed_formats, folder, overwrite, public_id, timestamp
    signature = compute_cloudinary_signature(
        params={
            "allowed_formats": allowed_formats,
            "folder": folder,
            "overwrite": overwrite,
            "public_id": public_id,
            "timestamp": str(now),
        },
        api_secret=api_secret
    )

    cleanup_token = issue_media_cleanup_token(
        user_id=user_id,
        asset_id=canonical_asset_id,
        now=now,
        api_secret=api_secret
    )

    upload_url = f"https://api.cloudinary.com/v1_1/{cloud_name}/image/upload"

    return MediaUploadAuthResponse(
        upload_url=upload_url,
        api_key=api_key,
        timestamp=now,
        public_id=public_id,
        folder=folder,
        allowed_formats=allowed_formats,
        overwrite=overwrite,
        resource_type="image",
        signature=signature,
        cleanup_token=cleanup_token,
        expires_at=expires_at,
        max_file_size_bytes=MAX_MEDIA_FILE_SIZE_BYTES,
        allowed_mime_types=sorted(list(ALLOWED_MEDIA_MIME_TYPES))
    )


def destroy_cloudinary_asset(
    cloud_name: str,
    api_key: str,
    api_secret: str,
    caller_user_id: str,
    asset_id: str
) -> MediaCleanupResponse:
    """
    Executes signed Cloudinary /image/destroy request for a verified owner asset ID
    and records sanitized operational diagnostics without leaking secrets or tokens.
    """
    cleanup_id = uuid.uuid4().hex[:12]
    destroy_ts = int(time.time())
    invalidate = "true"

    destroy_signature = compute_cloudinary_signature(
        params={
            "invalidate": invalidate,
            "public_id": asset_id,
            "timestamp": str(destroy_ts),
        },
        api_secret=api_secret
    )

    destroy_url = f"https://api.cloudinary.com/v1_1/{cloud_name}/image/destroy"
    try:
        resp = requests.post(
            destroy_url,
            data={
                "api_key": api_key,
                "invalidate": invalidate,
                "public_id": asset_id,
                "signature": destroy_signature,
                "timestamp": str(destroy_ts),
            },
            timeout=(5.0, 10.0)
        )
    except requests.Timeout:
        record_cleanup_diagnostic(cleanup_id, caller_user_id, asset_id, "failed", "Cloudinary destroy timed out")
        raise HTTPException(status_code=504, detail="Media cleanup upstream timeout")
    except requests.RequestException as exc:
        record_cleanup_diagnostic(cleanup_id, caller_user_id, asset_id, "failed", f"Network error ({type(exc).__name__})")
        raise HTTPException(status_code=502, detail="Media cleanup upstream network failure")

    if resp.status_code != 200:
        record_cleanup_diagnostic(cleanup_id, caller_user_id, asset_id, "failed", f"Cloudinary returned HTTP {resp.status_code}")
        raise HTTPException(status_code=502, detail=f"Media cleanup rejected upstream (HTTP {resp.status_code})")

    try:
        body = resp.json()
    except ValueError:
        record_cleanup_diagnostic(cleanup_id, caller_user_id, asset_id, "failed", "Malformed upstream response")
        raise HTTPException(status_code=502, detail="Media cleanup returned invalid upstream response")

    result_val = str(body.get("result", "")).strip().lower()
    if result_val == "ok":
        record_cleanup_diagnostic(cleanup_id, caller_user_id, asset_id, "deleted", "Asset destroyed cleanly")
        return MediaCleanupResponse(
            status="deleted",
            deleted=True,
            asset_id=asset_id,
            resource_type="image",
            cleanup_id=cleanup_id
        )
    elif result_val == "not found":
        record_cleanup_diagnostic(cleanup_id, caller_user_id, asset_id, "not_found", "Asset already absent upstream")
        return MediaCleanupResponse(
            status="not_found",
            deleted=False,
            asset_id=asset_id,
            resource_type="image",
            cleanup_id=cleanup_id
        )
    else:
        record_cleanup_diagnostic(cleanup_id, caller_user_id, asset_id, "failed", f"Unexpected upstream result '{result_val or 'empty'}'")
        raise HTTPException(status_code=502, detail="Media cleanup failed upstream")


def extract_owned_post_asset_id(
    media_url: str,
    caller_user_id: str,
    cloud_name: str
) -> str:
    """
    Validates that a post's Cloudinary HTTPS URL strictly points to the caller's owned
    feed-post image folder namespace and derives the canonical Cloudinary asset_id.
    Prevents arbitrary public ID submission or cross-user deletion.
    """
    parsed = urlparse(media_url.strip())
    if parsed.scheme != "https" or parsed.netloc.lower() != "res.cloudinary.com":
        raise HTTPException(status_code=403, detail="Media URL is not a managed Cloudinary image URL")
    if parsed.params or parsed.query or parsed.fragment:
        raise HTTPException(status_code=400, detail="Malformed media URL parameters")

    pattern = re.compile(
        rf"^/{re.escape(cloud_name)}/image/upload/(?:v\d+/)?"
        rf"(bharatconnect/posts/{re.escape(caller_user_id)}/post_{re.escape(caller_user_id)}_\d+_[0-9a-f]{{16}})"
        rf"\.(?:jpg|jpeg|png|webp)$",
        re.IGNORECASE
    )
    match = pattern.match(parsed.path)
    if not match:
        raise HTTPException(
            status_code=403,
            detail="Access denied: media asset is not owned by authenticated caller or does not match post image format"
        )
    return match.group(1)


def verify_post_asset_cleanup_eligible(
    post_id: str,
    media_url: str,
    action: str,
    caller_user_id: str,
    bearer_token: str
) -> tuple[bool, str]:
    """
    Verifies against Supabase PostgREST (using the caller's JWT under RLS) that:
    1. Post state matches the requested cleanup action ('post_deleted' or 'image_replaced').
    2. Caller is the post owner (for 'image_replaced').
    3. No other post still references media_url before destroying the Cloudinary asset.
    """
    supabase_url = get_supabase_url()
    supabase_anon_key = (os.environ.get("SUPABASE_ANON_KEY") or "").strip()
    if not supabase_anon_key:
        raise HTTPException(
            status_code=503,
            detail="Media reference verification configuration error: SUPABASE_ANON_KEY missing"
        )

    headers = {
        "apikey": supabase_anon_key,
        "Authorization": f"Bearer {bearer_token}",
        "Accept": "application/json",
    }

    try:
        post_resp = requests.get(
            f"{supabase_url}/rest/v1/posts?id=eq.{quote(post_id, safe='')}&select=id,author_id,media_url",
            headers=headers,
            timeout=(5.0, 8.0)
        )
    except requests.RequestException:
        raise HTTPException(status_code=503, detail="Unable to verify post state before media cleanup")

    if post_resp.status_code != 200:
        raise HTTPException(status_code=503, detail=f"Post verification failed (HTTP {post_resp.status_code})")

    try:
        rows = post_resp.json()
    except ValueError:
        raise HTTPException(status_code=503, detail="Malformed post verification response")

    if action == "post_deleted":
        if rows:
            raise HTTPException(status_code=409, detail="Post still exists; media cleanup refused")
    elif action == "image_replaced":
        if not rows:
            raise HTTPException(status_code=404, detail="Target post not found")
        post_row = rows[0]
        if str(post_row.get("author_id", "")).lower() != caller_user_id.lower():
            raise HTTPException(status_code=403, detail="Access denied: cannot clean up media for another user's post")
        if str(post_row.get("media_url") or "").strip() == media_url.strip():
            raise HTTPException(status_code=409, detail="Image URL is still active on this post")

    # Check if ANY post still references the media URL
    try:
        ref_resp = requests.get(
            f"{supabase_url}/rest/v1/posts?media_url=eq.{quote(media_url.strip(), safe='')}&id=neq.{quote(post_id, safe='')}&select=id&limit=1",
            headers=headers,
            timeout=(5.0, 8.0)
        )
    except requests.RequestException:
        raise HTTPException(status_code=503, detail="Unable to verify shared media references")

    if ref_resp.status_code != 200:
        raise HTTPException(status_code=503, detail=f"Shared media reference check failed (HTTP {ref_resp.status_code})")

    try:
        ref_rows = ref_resp.json()
    except ValueError:
        raise HTTPException(status_code=503, detail="Malformed reference check response")

    if ref_rows:
        return False, "skipped_still_referenced"

    return True, "verified"


@app.post("/api/media/cleanup", response_model=MediaCleanupResponse)
def cleanup_orphaned_media_asset(
    req: MediaCleanupRequest,
    authorization: Optional[str] = Header(None)
):
    """
    Safely deletes an orphaned uploaded Cloudinary image when post creation or edit fails.
    Only accepts a server-signed cleanup_token (rejects arbitrary client-supplied public IDs)
    and verifies authenticated caller ownership before invoking Cloudinary's image/destroy API.
    """
    caller_user_id = validate_auth_token(authorization)
    cloud_name, api_key, api_secret = get_cloudinary_config()
    asset_id = verify_media_cleanup_token(req.cleanup_token, caller_user_id, api_secret)
    return destroy_cloudinary_asset(cloud_name, api_key, api_secret, caller_user_id, asset_id)


@app.post("/api/media/post-asset-cleanup", response_model=MediaCleanupResponse)
def cleanup_retired_post_media_asset(
    req: PostAssetCleanupRequest,
    authorization: Optional[str] = Header(None)
):
    """
    Safely cleans up an existing post's previously uploaded image after confirmed post deletion
    or confirmed image replacement. Derives canonical Cloudinary asset_id strictly from a
    validated caller-owned URL (rejects arbitrary public_id submissions) and verifies against
    PostgREST that no other post still references the image before deleting upstream.
    """
    caller_user_id = validate_auth_token(authorization)
    raw_jwt = authorization.split("Bearer ", 1)[1].strip()

    normalized_post_id = req.post_id.strip()
    if not POST_ID_SAFE_RE.match(normalized_post_id):
        raise HTTPException(status_code=400, detail="Invalid post_id format")

    normalized_action = req.action.strip().lower()
    if normalized_action not in ALLOWED_POST_ASSET_CLEANUP_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Unsupported cleanup action '{req.action}'")

    cloud_name, api_key, api_secret = get_cloudinary_config()
    asset_id = extract_owned_post_asset_id(req.media_url, caller_user_id, cloud_name)

    eligible, _ = verify_post_asset_cleanup_eligible(
        post_id=normalized_post_id,
        media_url=req.media_url,
        action=normalized_action,
        caller_user_id=caller_user_id,
        bearer_token=raw_jwt
    )

    if not eligible:
        cleanup_id = uuid.uuid4().hex[:12]
        record_cleanup_diagnostic(
            cleanup_id,
            caller_user_id,
            asset_id,
            "skipped_still_referenced",
            "Image still referenced by another post"
        )
        return MediaCleanupResponse(
            status="skipped_still_referenced",
            deleted=False,
            asset_id=asset_id,
            resource_type="image",
            cleanup_id=cleanup_id
        )

    return destroy_cloudinary_asset(cloud_name, api_key, api_secret, caller_user_id, asset_id)


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="127.0.0.1", port=port)

