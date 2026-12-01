"""
api.py
FastAPI service around your tuned XGBoost pipeline.

Endpoints:
  GET  /health
  POST /predict            -> reliability score for ONE client-provider-time combo
  POST /recommend          -> ranked list of ALL matching providers for a booking request
  POST /recommend/new-providers -> up to N new (no-history) providers not in the top N
  GET  /locate             -> nearest named area + coverage for an exact lat/lng
  PUT  /profile/location   -> save a client's home / provider's base location
  POST /auth/register      -> create a client or provider account
  POST /auth/login         -> verify credentials, return user_id/role/client_id or provider_id
  GET  /profile            -> role-appropriate profile fields for a user_id
  GET  /notifications      -> a user's notifications, newest first
  PATCH /notifications/{id}/read -> marks one notification as read
  POST /bookings           -> client books a provider (score recomputed server-side)
  GET  /bookings           -> a client's or a provider's bookings, newest first
  PATCH /bookings/{id}/status -> confirm / decline / cancel / complete a booking
  POST /bookings/{id}/review -> client's rating and optional feedback after completion
  GET  /providers/{id}/availability -> a provider's weekly availability slots
  PUT  /providers/{id}/availability -> replace a provider's weekly availability

Run with:  uvicorn api:app --reload --port 8000
Docs at:   http://localhost:8000/docs
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional
import joblib
import pandas as pd
import psycopg2

from feature_engineering import (
    load_reference_data,
    build_feature_row,
    nearest_area,
    MAX_KM_FROM_NEAREST_AREA,
    MODEL_FEATURES,
    TIME_SLOT_RANGES,
    is_provider_available,
    _get_db_connection,
    _hash_password,
    _verify_password,
)
from explain import behind_top, describe, feature_contributions

EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

app = FastAPI(title="Nairobi Context-Aware Provider Reliability API", version="1.0")

# Comma-separated list, e.g. "https://naiserve.vercel.app,http://localhost:3000".
# Defaults to "*" for local development. The frontend never sends cookies, so
# credentials stay off (they are also invalid together with a "*" origin).
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).resolve().parent
MODEL_PATH = BASE_DIR / "models" / "xgboost_arrival_reliability_pipeline.pkl"
if not MODEL_PATH.exists():
    MODEL_PATH = BASE_DIR / "xgboost_arrival_reliability_pipeline.pkl"

pipeline = joblib.load(MODEL_PATH)
ref = load_reference_data()

MODEL_METRICS_PATH = BASE_DIR / "results" / "latest_model_metrics.json"
_retrain_lock = threading.Lock()
_retrain_state = {
    "status": "idle",
    "requested_by": None,
    "requested_at": None,
    "completed_at": None,
    "message": "No retraining job has run in this API process.",
}


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
# Slots the product offers. Anything else used to fall through to a default
# congestion lookup and return a confidently wrong score (#42). "night" was
# removed (#67): no provider in the dataset works nights, so every night
# request came back empty. The model still knows the category (it is in the
# training data); it is just not bookable.
TIME_SLOTS = ["morning_rush", "midday", "evening_rush", "weekend_day"]
DAY_TYPES = ["weekday", "weekend"]


def _canonical(value, allowed, field_name):
    """Normalise display labels ("Morning Rush") and reject unknown values."""
    normalised = str(value).strip().lower().replace(" ", "_")
    if normalised not in allowed:
        raise ValueError(f"{field_name} must be one of {allowed}, got {value!r}")
    return normalised


# Job dates (#82) are Nairobi calendar dates. East Africa Time is UTC+3 all
# year, so a fixed offset is exact and needs no timezone database.
NAIROBI_TZ = timezone(timedelta(hours=3))
JOB_DATE_MAX_DAYS_AHEAD = 60


def _today_in_nairobi():
    return _now_in_nairobi().date()


def _now_in_nairobi():
    return datetime.now(NAIROBI_TZ)


def _check_job_date(job_date):
    today = _today_in_nairobi()
    if job_date < today:
        raise ValueError("job_date cannot be in the past.")
    if job_date > today + timedelta(days=JOB_DATE_MAX_DAYS_AHEAD):
        raise ValueError(f"job_date cannot be more than {JOB_DATE_MAX_DAYS_AHEAD} days ahead.")


def _check_job_time_slot(job_date, time_slot):
    """Reject a same-day slot once its Nairobi-time window has ended."""
    now = _now_in_nairobi()
    if job_date != now.date():
        return
    _, end = TIME_SLOT_RANGES[time_slot]
    end_hour, end_minute = (int(part) for part in end.split(":"))
    if now.hour * 60 + now.minute >= end_hour * 60 + end_minute:
        label = time_slot.replace("_", " ")
        raise ValueError(f"The {label} time slot has already ended today at {end} Nairobi time.")


def _day_type_of(job_date):
    return "weekend" if job_date.weekday() >= 5 else "weekday"


class ContextFields(BaseModel):
    time_slot: str = Field(..., examples=["evening_rush"])
    # Send job_date, day_type, or both if they agree. With a date, day_type is
    # derived from it and availability is checked for that weekday. The model
    # only ever sees day_type/time_slot: the date itself is not a feature.
    day_type: Optional[str] = Field(None, examples=["weekday"])
    job_date: Optional[date] = Field(None, examples=["2026-10-13"])

    @field_validator("time_slot")
    @classmethod
    def _check_time_slot(cls, v):
        return _canonical(v, TIME_SLOTS, "time_slot")

    @field_validator("day_type")
    @classmethod
    def _check_day_type(cls, v):
        return None if v is None else _canonical(v, DAY_TYPES, "day_type")

    @model_validator(mode="after")
    def _day_from_date(self):
        if self.job_date is None:
            if self.day_type is None:
                raise ValueError("Send job_date or day_type.")
            return self
        _check_job_date(self.job_date)
        _check_job_time_slot(self.job_date, self.time_slot)
        derived = _day_type_of(self.job_date)
        if self.day_type is not None and self.day_type != derived:
            raise ValueError(f"{self.job_date.isoformat()} is a {self.job_date.strftime('%A')}, "
                             f"so day_type must be '{derived}'.")
        self.day_type = derived
        return self

    @property
    def availability_day(self):
        """What availability is checked against: the date's own weekday when a
        date was given, otherwise any day of the requested day type."""
        return self.job_date.strftime("%A") if self.job_date else self.day_type

class LocationFields(BaseModel):
    """Exact job location (#72). When sent, it is used for distance (the model
    was trained on point-to-point distances) and client_area is derived from
    it; otherwise client_area's centroid is used, as before."""
    client_area: Optional[str] = Field(None, examples=["Kilimani"])
    client_lat: Optional[float] = Field(None, ge=-90, le=90, examples=[-1.2921])
    client_lng: Optional[float] = Field(None, ge=-180, le=180, examples=[36.7801])

    @model_validator(mode="after")
    def _location_given(self):
        if (self.client_lat is None) != (self.client_lng is None):
            raise ValueError("Send both client_lat and client_lng, or neither.")
        if self.client_lat is None and not self.client_area:
            raise ValueError("Send client_area, or client_lat and client_lng.")
        return self


class PredictRequest(ContextFields, LocationFields):
    provider_id: str = Field(..., examples=["P0001"])


class PredictResponse(BaseModel):
    provider_id: str
    reliability_score: float
    estimated_travel_min: float
    distance_km: float
    primary_corridor: str
    explanation: str
    # Reliability points each feature added to (+) or took from (-) the score,
    # relative to a typical booking, from the model itself (#103).
    factors: dict[str, float] = Field(default_factory=dict)


class RecommendRequest(ContextFields, LocationFields):
    service_type: str = Field(..., examples=["plumber"])
    top_n: Optional[int] = 5
    # Optional filters (#79), applied after ranking and before the top_n cut:
    # they only remove providers, never change a score or the order.
    max_hourly_rate_ksh: Optional[int] = Field(None, ge=1)
    min_rating: Optional[float] = Field(None, ge=1, le=5)
    verified_only: bool = False


class NewProvidersRequest(RecommendRequest):
    # top_n is the size of the main ranked list the client is showing, so
    # providers already in it are not repeated; limit caps this section.
    top_n: Optional[int] = 10
    limit: int = Field(2, ge=1, le=5)


class RankedProvider(BaseModel):
    provider_id: str
    name: str
    reliability_score: float
    estimated_travel_min: float
    distance_km: float
    hourly_rate_ksh: int
    rating: Optional[float] = None  # None until a new provider has been rated
    review_count: int = 0  # live NaiServe reviews, not imported dataset history
    is_new: bool = False  # no job history yet; score uses the cold-start prior (#52)
    is_verified: bool = False
    explanation: str
    factors: dict[str, float] = Field(default_factory=dict)  # see PredictResponse


class RegisterRequest(BaseModel):
    email: str
    password: str
    role: str = Field(..., examples=["client", "provider"])
    name: str
    phone: str
    area_id: Optional[str] = None  # client: required unless lat/lng given
    base_area_id: Optional[str] = None  # provider: required unless lat/lng given
    # Exact home (client) or base (provider) location; the area is derived from it (#72)
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lng: Optional[float] = Field(None, ge=-180, le=180)
    service_type: Optional[str] = None  # required when role == "provider"
    hourly_rate_ksh: Optional[int] = None  # required when role == "provider"


class RegisterResponse(BaseModel):
    user_id: str
    role: str


class LoginRequest(BaseModel):
    email: str
    password: str


class LoginResponse(BaseModel):
    user_id: str
    role: str
    name: Optional[str] = None
    client_id: Optional[str] = None
    provider_id: Optional[str] = None
    # Signed, expiring session token. Only the /admin endpoints require it so
    # far; client and provider endpoints still trust the claimed id (#84).
    token: Optional[str] = None


class ProfileResponse(BaseModel):
    user_id: str
    role: str
    name: Optional[str] = None
    email: str
    phone: Optional[str] = None
    area_name: Optional[str] = None  # client only
    base_area_name: Optional[str] = None  # provider only
    service_type: Optional[str] = None  # provider only
    hourly_rate_ksh: Optional[int] = None  # provider only
    rating: Optional[float] = None  # provider only
    review_count: Optional[int] = None  # provider only; zero = no live reviews
    completion_rate: Optional[float] = None  # provider only
    experience_years: Optional[float] = None  # provider only
    is_verified: Optional[bool] = None  # provider only
    lat: Optional[float] = None  # saved home (client) / base (provider) location
    lng: Optional[float] = None
    member_since: Optional[datetime] = None


class NotificationResponse(BaseModel):
    notification_id: int
    user_id: str
    message: str
    is_read: bool
    created_at: datetime


class BookingCreateRequest(ContextFields, LocationFields):
    client_id: str = Field(..., examples=["C0501"])
    provider_id: str = Field(..., examples=["P0023"])
    # Where exactly to go (#105). An area alone ("Kilimani") is not enough to
    # find a house, so directions are required unless an exact point was shared.
    location_details: Optional[str] = Field(
        None, max_length=300, examples=["Argwings Kodhek Rd, Galana Plaza, Apt 4B. Call at the gate."]
    )

    @field_validator("location_details")
    @classmethod
    def _trim_location_details(cls, value):
        return (value.strip() or None) if value is not None else None

    @model_validator(mode="after")
    def _directions_or_exact_point(self):
        if self.client_lat is None and not self.location_details:
            raise ValueError(
                "Add directions for the provider (building, house number or landmark), "
                "or share an exact location."
            )
        return self


class BookingStatusUpdate(BaseModel):
    status: str = Field(..., examples=["confirmed"])
    actor: str = Field(..., examples=["provider"])  # "client" or "provider"
    actor_id: str = Field(..., examples=["P0023"])  # must own the booking
    # Only for status "cancelled" (#81): required when the booking was already
    # confirmed, optional when a pending request is declined or withdrawn.
    reason: Optional[str] = Field(None, max_length=300)

    @field_validator("reason")
    @classmethod
    def _trim_reason(cls, value):
        return (value.strip() or None) if value is not None else None


class RescheduleProposal(BaseModel):
    """A new date and time slot for a pending or confirmed booking (#83)."""
    actor: str = Field(..., examples=["client"])  # "client" or "provider"
    actor_id: str = Field(..., examples=["C0501"])  # must own the booking
    job_date: date = Field(..., examples=["2026-10-20"])
    time_slot: str = Field(..., examples=["midday"])

    @field_validator("time_slot")
    @classmethod
    def _check_time_slot(cls, v):
        return _canonical(v, TIME_SLOTS, "time_slot")

    @field_validator("job_date")
    @classmethod
    def _check_date(cls, v):
        _check_job_date(v)
        return v

    @model_validator(mode="after")
    def _check_slot_has_not_ended(self):
        _check_job_time_slot(self.job_date, self.time_slot)
        return self


class RescheduleDecision(BaseModel):
    actor: str = Field(..., examples=["provider"])
    actor_id: str = Field(..., examples=["P0023"])
    # The other party accepts or declines; the proposer may withdraw.
    decision: str = Field(..., examples=["accept"])


class BookingReschedule(BaseModel):
    proposed_by: str  # "client" / "provider"
    job_date: date
    time_slot: str
    created_at: datetime


class ReviewCreateRequest(BaseModel):
    client_id: str
    rating: int = Field(..., strict=True, ge=1, le=5)
    comment: Optional[str] = Field(None, max_length=1000)

    @field_validator("comment")
    @classmethod
    def _trim_comment(cls, value):
        return (value.strip() or None) if value is not None else None


class BookingReview(BaseModel):
    rating: int
    comment: Optional[str] = None
    created_at: datetime


class BookingResponse(BaseModel):
    booking_id: int
    client_id: str
    client_name: Optional[str] = None
    provider_id: str
    provider_name: Optional[str] = None
    provider_hourly_rate_ksh: Optional[int] = None
    service_type: str
    client_area: str
    time_slot: str
    day_type: str
    job_date: Optional[date] = None  # None for bookings made before dates were collected
    reliability_score: Optional[float] = None
    client_lat: Optional[float] = None  # exact job location, if the client shared one
    client_lng: Optional[float] = None
    # Directions and phone numbers (#105). Filled per viewer by
    # _booking_for_viewer: the provider gets location and the client's phone
    # only while the booking is confirmed; the client gets the provider's phone
    # only while confirmed.
    location_details: Optional[str] = None
    client_phone: Optional[str] = None
    provider_phone: Optional[str] = None
    status: str
    cancelled_by: Optional[str] = None  # "client" / "provider"; None if not recorded
    cancellation_reason: Optional[str] = None
    created_at: datetime
    review: Optional[BookingReview] = None
    reschedule: Optional[BookingReschedule] = None  # the open proposal, if any (#83)


class LocateResponse(BaseModel):
    area_id: str
    area_name: str
    distance_km: float  # from the nearest named area's centroid
    covered: bool


class LocationUpdate(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class AdminVerificationUpdate(BaseModel):
    decision: str = Field(..., examples=["approve"])
    note: Optional[str] = Field(None, max_length=500)

    @field_validator("decision")
    @classmethod
    def _valid_decision(cls, value):
        decision = value.strip().lower()
        if decision not in ("approve", "reject"):
            raise ValueError("decision must be 'approve' or 'reject'.")
        return decision

    @field_validator("note")
    @classmethod
    def _trim_note(cls, value):
        return (value.strip() or None) if value is not None else None


class AdminProviderResponse(BaseModel):
    provider_id: str
    name: str
    service_type: str
    base_area_name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    status: str
    is_verified: bool
    review_note: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    reviewed_by: Optional[str] = None
    registered_at: Optional[datetime] = None


class AdminRegistrationResponse(BaseModel):
    # Email is deliberately left out: admin endpoints are not yet protected by
    # server-side sessions (issue #84), so this list must not expose contact data.
    user_id: str
    role: str
    name: Optional[str] = None
    registered_at: Optional[datetime] = None


# ---------------------------------------------------------------------------
# Auth helpers (users / clients / service_providers tables)
# ---------------------------------------------------------------------------
def _next_id(cursor, table, id_column, prefix):
    cursor.execute(f"SELECT {id_column} FROM {table} ORDER BY {id_column} DESC LIMIT 1")
    row = cursor.fetchone()
    last_num = int(row[0][len(prefix):]) if row and row[0] else 0
    return f"{prefix}{last_num + 1:04d}"


def _email_exists(cursor, email):
    cursor.execute("SELECT 1 FROM users WHERE email = %s", (email,))
    return cursor.fetchone() is not None


def _fetch_user_by_email(cursor, email):
    cursor.execute(
        """
        SELECT u.user_id, u.password_hash, u.role, u.client_id, u.provider_id,
               COALESCE(c.name, sp.name) AS name
        FROM users u
        LEFT JOIN clients c ON u.client_id = c.client_id
        LEFT JOIN service_providers sp ON u.provider_id = sp.provider_id
        WHERE u.email = %s
        """,
        (email,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return {
        "user_id": row[0],
        "password_hash": row[1],
        "role": row[2],
        "client_id": row[3],
        "provider_id": row[4],
        "name": row[5],
    }


def _insert_client(cursor, client_id, name, area_id, phone, email, lat=None, lng=None):
    # ST_MakePoint(NULL, NULL) is NULL, so no location is stored when none was shared.
    cursor.execute(
        """
        INSERT INTO clients (client_id, name, area_id, phone, email, location)
        VALUES (%s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
        """,
        (client_id, name, area_id, phone, email, lng, lat),
    )


def _insert_provider(cursor, provider_id, name, base_area_id, service_type, hourly_rate_ksh, phone,
                     lat=None, lng=None):
    cursor.execute(
        """
        INSERT INTO service_providers
            (provider_id, name, base_area_id, service_type, is_verified, total_jobs, hourly_rate_ksh, phone,
             location)
        VALUES (%s, %s, %s, %s, false, 0, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
        """,
        (provider_id, name, base_area_id, service_type, hourly_rate_ksh, phone, lng, lat),
    )


def _insert_user(cursor, user_id, email, password_hash, role, client_id, provider_id):
    cursor.execute(
        """
        INSERT INTO users (user_id, email, password_hash, role, client_id, provider_id)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (user_id, email, password_hash, role, client_id, provider_id),
    )


# ---------------------------------------------------------------------------
# Administrator session tokens (#101). Login returns a signed, expiring token;
# every /admin endpoint takes the caller's identity from it instead of an id
# sent by the browser, then re-checks the admin role in the database.
# Client and provider endpoints still trust the claimed id (#84).
# ---------------------------------------------------------------------------
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_HOURS", "12")) * 3600
_EPHEMERAL_SESSION_SECRET = secrets.token_bytes(32)


def _session_secret() -> bytes:
    """SESSION_SECRET if set; otherwise a key derived from DB_PASSWORD.

    The derived key keeps an existing deployment working without a new
    setting, and is never the password itself. With neither set (bare local
    runs) a random per-process key is used, so tokens end when the API restarts.
    """
    explicit = os.environ.get("SESSION_SECRET")
    if explicit:
        return explicit.encode()
    db_password = os.environ.get("DB_PASSWORD")
    if db_password:
        return hmac.new(db_password.encode(), b"naiserve-session-v1", hashlib.sha256).digest()
    return _EPHEMERAL_SESSION_SECRET


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _sign(body: str) -> str:
    return _b64url(hmac.new(_session_secret(), body.encode(), hashlib.sha256).digest())


def _issue_session_token(user_id, role, now=None):
    """`<payload>.<signature>`: base64url JSON {sub, role, exp}, HMAC-SHA256 signed."""
    issued = int(time.time() if now is None else now)
    payload = {"sub": user_id, "role": role, "exp": issued + SESSION_TTL_SECONDS}
    body = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_sign(body)}"


def _verify_session_token(token):
    """Payload dict for a genuine, unexpired token; None for anything else."""
    try:
        body, signature = token.split(".")
        if not hmac.compare_digest(signature, _sign(body)):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if int(payload["exp"]) <= time.time():
            return None
        return payload
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def require_admin_session(authorization: Optional[str] = Header(None)) -> str:
    """User id from a verified Bearer token. Endpoints still re-check the admin
    role in the database, so a demoted account loses access immediately."""
    scheme, _, token = (authorization or "").partition(" ")
    payload = _verify_session_token(token.strip()) if scheme.lower() == "bearer" else None
    if not isinstance(payload, dict) or not payload.get("sub"):
        raise HTTPException(
            401,
            "Your admin session is missing or has expired. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return payload["sub"]


def _require_admin(cursor, user_id):
    cursor.execute("SELECT role FROM users WHERE user_id = %s", (user_id,))
    row = cursor.fetchone()
    if row is None or row[0] != "admin":
        raise HTTPException(403, "An administrator account is required.")


def _admin_provider_from_row(row):
    return {
        "provider_id": row[0],
        "name": row[1],
        "service_type": row[2],
        "base_area_name": row[3],
        "phone": row[4],
        "email": row[5],
        "is_verified": bool(row[6]),
        "status": row[7],
        "review_note": row[8],
        "reviewed_at": row[9],
        "reviewed_by": row[10],
        "registered_at": row[11].replace(tzinfo=timezone.utc) if row[11] and row[11].tzinfo is None else row[11],
    }


def _fetch_admin_providers(cursor, status=None, provider_id=None):
    cursor.execute(
        """
        SELECT sp.provider_id, sp.name, sp.service_type, na.area_name, sp.phone,
               u.email, sp.is_verified,
               COALESCE(pir.status, CASE WHEN sp.is_verified THEN 'approved' ELSE 'pending' END),
               pir.note, pir.reviewed_at, pir.reviewed_by, u.created_at
        FROM service_providers sp
        LEFT JOIN nairobi_areas na ON na.area_id = sp.base_area_id
        LEFT JOIN users u ON u.provider_id = sp.provider_id AND u.role = 'provider'
        LEFT JOIN provider_identity_reviews pir ON pir.provider_id = sp.provider_id
        WHERE (%s IS NULL OR sp.provider_id = %s)
        ORDER BY sp.name, sp.provider_id
        """,
        (provider_id, provider_id),
    )
    providers = [_admin_provider_from_row(row) for row in cursor.fetchall()]
    return [provider for provider in providers if status is None or provider["status"] == status]


def _load_model_metrics():
    try:
        return json.loads(MODEL_METRICS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"dataset": "unknown", "message": "Model metrics artifact is unavailable."}


def _run_model_retraining(requested_by):
    global pipeline
    with _retrain_lock:
        _retrain_state.update(status="running", message="Training and evaluation are in progress.")
    try:
        from finalize_model import train_and_evaluate

        replacement, metrics = train_and_evaluate(save=True)
        pipeline = replacement
        with _retrain_lock:
            _retrain_state.update(
                status="succeeded",
                completed_at=datetime.now(timezone.utc).isoformat(),
                message=(
                    f"Retraining completed on {metrics['records']} synthetic records; "
                    f"held-out RMSE {metrics['test']['rmse']:.4f}."
                ),
            )
    except Exception as exc:
        with _retrain_lock:
            _retrain_state.update(
                status="failed",
                completed_at=datetime.now(timezone.utc).isoformat(),
                message=f"Retraining failed: {exc}",
            )


def _add_provider_to_cache(provider_id, req, base_area_id=None, lat=None, lng=None):
    """ref['providers'] is loaded once at startup; without this a provider who
    just registered is "unknown" to /predict, /recommend and /bookings until
    the API restarts (#52). Columns mirror _PROVIDERS_SQL; history fields stay
    empty, so scoring uses the cold-start completion rate."""
    areas = ref["areas"]
    match = areas.loc[areas["area_id"] == (base_area_id or req.base_area_id), "area_name"]
    new_row = pd.DataFrame([{
        "provider_id": provider_id,
        "name": req.name.strip(),
        "service_type": req.service_type,
        "base_area_name": match.iloc[0] if not match.empty else None,
        "rating": None,
        "completion_rate": None,
        "experience_years": None,
        "avg_response_min": None,
        "total_jobs": 0,
        "is_verified": False,
        "hourly_rate_ksh": req.hourly_rate_ksh,
        "lat": lat,
        "lng": lng,
    }])
    ref["providers"] = pd.concat([ref["providers"], new_row], ignore_index=True)


# ---------------------------------------------------------------------------
# Profile helpers (users joined to clients/service_providers, same COALESCE
# pattern as _fetch_user_by_email above -- not reinvented)
# ---------------------------------------------------------------------------
def _fetch_profile(cursor, user_id):
    cursor.execute(
        """
        SELECT u.user_id, u.role, u.email, u.created_at,
               c.name, c.phone, na_c.area_name,
               sp.name, sp.phone, na_p.area_name, sp.service_type,
               sp.hourly_rate_ksh, sp.rating, sp.completion_rate,
               sp.experience_years, sp.is_verified,
               ST_Y(COALESCE(c.location, sp.location)), ST_X(COALESCE(c.location, sp.location)),
               (SELECT COUNT(*) FROM booking_reviews r
                JOIN bookings b ON b.booking_id = r.booking_id WHERE b.provider_id = sp.provider_id)
        FROM users u
        LEFT JOIN clients c ON u.client_id = c.client_id
        LEFT JOIN nairobi_areas na_c ON c.area_id = na_c.area_id
        LEFT JOIN service_providers sp ON u.provider_id = sp.provider_id
        LEFT JOIN nairobi_areas na_p ON sp.base_area_id = na_p.area_id
        WHERE u.user_id = %s
        """,
        (user_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    member_since = row[3]
    return {
        "user_id": row[0],
        "role": row[1],
        "email": row[2],
        # Same naive-but-actually-UTC timestamp as notifications above.
        "member_since": member_since.replace(tzinfo=timezone.utc) if member_since else None,
        "name": row[4] or row[7],
        "phone": row[5] or row[8],
        "area_name": row[6],
        "base_area_name": row[9],
        "service_type": row[10],
        "hourly_rate_ksh": row[11],
        "rating": row[12],
        "completion_rate": row[13],
        "experience_years": row[14],
        "is_verified": row[15],
        "lat": row[16],
        "lng": row[17],
        "review_count": row[18] if row[1] == "provider" else None,
    }


# ---------------------------------------------------------------------------
# Notification helpers
# ---------------------------------------------------------------------------
def _row_to_notification(row):
    created_at = row[4]
    return {
        "notification_id": row[0],
        "user_id": row[1],
        "message": row[2],
        "is_read": row[3],
        # Postgres returns a naive datetime for TIMESTAMP columns, but it's
        # actually UTC (session tz) -- mark it explicitly so JSON/JS clients
        # don't misread it as local time.
        "created_at": created_at.replace(tzinfo=timezone.utc) if created_at else None,
    }


def _insert_notification(cursor, user_id, message):
    cursor.execute(
        """
        INSERT INTO notifications (user_id, message)
        VALUES (%s, %s)
        RETURNING notification_id, user_id, message, is_read, created_at
        """,
        (user_id, message),
    )
    return _row_to_notification(cursor.fetchone())


def _fetch_notifications(cursor, user_id):
    cursor.execute(
        """
        SELECT notification_id, user_id, message, is_read, created_at
        FROM notifications
        WHERE user_id = %s
        ORDER BY created_at DESC
        """,
        (user_id,),
    )
    return [_row_to_notification(row) for row in cursor.fetchall()]


def _mark_notification_read(cursor, notification_id):
    cursor.execute(
        """
        UPDATE notifications SET is_read = true
        WHERE notification_id = %s
        RETURNING notification_id, user_id, message, is_read, created_at
        """,
        (notification_id,),
    )
    row = cursor.fetchone()
    return _row_to_notification(row) if row else None


# ---------------------------------------------------------------------------
# Booking helpers (live app bookings -- never historical_bookings, which is
# ML training data only)
# ---------------------------------------------------------------------------
# Which status changes each side may make. Anything not listed is rejected,
# e.g. a client can't confirm their own booking and nothing leaves 'completed'.
BOOKING_TRANSITIONS = {
    "client": {"pending": {"cancelled"}, "confirmed": {"cancelled"}},
    "provider": {"pending": {"confirmed", "cancelled"}, "confirmed": {"completed", "cancelled"}},
}

_BOOKING_SELECT = """
    SELECT b.booking_id, b.client_id, c.name, b.provider_id, sp.name, sp.hourly_rate_ksh,
           b.service_type, b.client_area, b.time_slot, b.day_type, b.reliability_score,
           b.status, b.created_at, b.client_lat, b.client_lng,
           r.rating, r.comment, r.created_at,
           b.cancelled_by, b.cancellation_reason, b.job_date,
           rs.proposed_by, rs.job_date, rs.time_slot, rs.created_at,
           b.location_details, c.phone, sp.phone
    FROM bookings b
    LEFT JOIN clients c ON b.client_id = c.client_id
    LEFT JOIN service_providers sp ON b.provider_id = sp.provider_id
    LEFT JOIN booking_reviews r ON r.booking_id = b.booking_id
    LEFT JOIN booking_reschedules rs ON rs.booking_id = b.booking_id AND rs.status = 'pending'
"""


def _row_to_booking(row):
    return {
        "booking_id": row[0],
        "client_id": row[1],
        "client_name": row[2],
        "provider_id": row[3],
        "provider_name": row[4],
        "provider_hourly_rate_ksh": row[5],
        "service_type": row[6],
        "client_area": row[7],
        "time_slot": row[8],
        "day_type": row[9],
        "reliability_score": float(row[10]) if row[10] is not None else None,
        "status": row[11],
        # Naive-but-UTC TIMESTAMP, same handling as notifications.
        "created_at": row[12].replace(tzinfo=timezone.utc),
        "client_lat": float(row[13]) if row[13] is not None else None,
        "client_lng": float(row[14]) if row[14] is not None else None,
        "review": {"rating": row[15], "comment": row[16], "created_at": row[17]}
        if row[15] is not None else None,
        "cancelled_by": row[18],
        "cancellation_reason": row[19],
        "job_date": row[20],
        "reschedule": {"proposed_by": row[21], "job_date": row[22], "time_slot": row[23],
                       "created_at": row[24]}
        if row[21] is not None else None,
        "location_details": row[25],
        "client_phone": row[26],
        "provider_phone": row[27],
    }


def _client_exists(cursor, client_id):
    cursor.execute("SELECT 1 FROM clients WHERE client_id = %s", (client_id,))
    return cursor.fetchone() is not None


def _insert_booking(cursor, client_id, provider_id, service_type, client_area, time_slot, day_type,
                    reliability_score, client_lat=None, client_lng=None, job_date=None,
                    location_details=None):
    cursor.execute(
        """
        INSERT INTO bookings
            (client_id, provider_id, service_type, client_area, time_slot, day_type, reliability_score,
             client_lat, client_lng, job_date, location_details)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING booking_id
        """,
        (client_id, provider_id, service_type, client_area, time_slot, day_type, reliability_score,
         client_lat, client_lng, job_date, location_details),
    )
    return cursor.fetchone()[0]


def _booking_for_viewer(booking, viewer):
    """The booking as one side may see it (#105).

    Before accepting, a provider sees only the area, which is enough to decide.
    Once the booking is confirmed, the provider also sees the exact point,
    the directions and the client's phone, and the client sees the provider's
    phone. Both are hidden again when the booking is completed or cancelled,
    so contact details are shared only while a job is live. Nobody gets their
    own phone number echoed back.

    Identity is still taken from the request, not verified (#84), so this is
    a privacy default, not a security boundary.
    """
    b = dict(booking)
    live = b["status"] == "confirmed"
    if viewer == "provider":
        b["provider_phone"] = None
        if not live:
            b.update(client_lat=None, client_lng=None, location_details=None, client_phone=None)
    else:
        b["client_phone"] = None
        if not live:
            b["provider_phone"] = None
    return BookingResponse(**b)


def _fetch_booking(cursor, booking_id):
    cursor.execute(_BOOKING_SELECT + " WHERE b.booking_id = %s", (booking_id,))
    row = cursor.fetchone()
    return _row_to_booking(row) if row else None


def _fetch_bookings(cursor, column, value):
    # column is chosen by the endpoint ("client_id"/"provider_id"), never user input.
    cursor.execute(_BOOKING_SELECT + f" WHERE b.{column} = %s ORDER BY b.created_at DESC", (value,))
    return [_row_to_booking(row) for row in cursor.fetchall()]


def _update_booking_status(cursor, booking_id, status, cancelled_by=None, reason=None):
    cursor.execute(
        "UPDATE bookings SET status = %s, cancelled_by = %s, cancellation_reason = %s WHERE booking_id = %s",
        (status, cancelled_by, reason, booking_id),
    )


def _insert_reschedule(cursor, booking_id, proposed_by, job_date, time_slot,
                       previous_job_date, previous_time_slot):
    cursor.execute(
        """
        INSERT INTO booking_reschedules
            (booking_id, proposed_by, job_date, time_slot, previous_job_date, previous_time_slot)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (booking_id, proposed_by, job_date, time_slot, previous_job_date, previous_time_slot),
    )


def _resolve_reschedule(cursor, booking_id, status):
    """Close the booking's open proposal, if it has one."""
    cursor.execute(
        "UPDATE booking_reschedules SET status = %s, resolved_at = NOW() "
        "WHERE booking_id = %s AND status = 'pending'",
        (status, booking_id),
    )


def _move_booking(cursor, booking_id, job_date, time_slot, day_type, reliability_score):
    cursor.execute(
        "UPDATE bookings SET job_date = %s, time_slot = %s, day_type = %s, reliability_score = %s "
        "WHERE booking_id = %s",
        (job_date, time_slot, day_type, reliability_score, booking_id),
    )


def _lock_booking(cursor, booking_id):
    # Serialise status changes/reviews before reading state. This prevents a
    # concurrent cancellation from overwriting a completed, reviewed booking.
    cursor.execute("SELECT booking_id FROM bookings WHERE booking_id = %s FOR UPDATE", (booking_id,))


def _fetch_current_ratings(provider_ids):
    """One batched DB read: ratings must not depend on a worker's startup cache."""
    if not provider_ids:
        return {}
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT sp.provider_id, sp.rating, COUNT(r.booking_id)
            FROM service_providers sp
            LEFT JOIN bookings b ON b.provider_id = sp.provider_id
            LEFT JOIN booking_reviews r ON r.booking_id = b.booking_id
            WHERE sp.provider_id = ANY(%s)
            GROUP BY sp.provider_id
            """, (provider_ids,),
        )
        return {row[0]: {"rating": float(row[1]) if row[1] is not None else None,
                         "review_count": row[2]} for row in cursor.fetchall()}
    finally:
        conn.close()


def _current_ratings(ranked):
    ratings = _fetch_current_ratings([p.provider_id for p in ranked])
    return [p.model_copy(update=ratings.get(p.provider_id, {})) for p in ranked]


def _user_id_for(cursor, column, value):
    """The login account linked to a client/provider, or None (most seeded
    providers come from the CSV and have no account to notify)."""
    cursor.execute(f"SELECT user_id FROM users WHERE {column} = %s", (value,))
    row = cursor.fetchone()
    return row[0] if row else None


def _pretty_date(job_date):
    """'Thu 3 Dec 2026': no leading zero on the day, the same as the web app (#113)."""
    return f"{job_date.strftime('%a')} {job_date.day} {job_date.strftime('%b %Y')}"


def _booking_label(booking):
    slot = booking["time_slot"].replace("_", " ")
    job_date = booking.get("job_date")
    when = _pretty_date(job_date) if job_date else booking["day_type"]
    return f"booking #{booking['booking_id']} ({booking['service_type']}, {booking['client_area']}, {slot}, {when})"


def _when_label(time_slot, job_date):
    return f"{time_slot.replace('_', ' ')}, {_pretty_date(job_date)}"


def _status_change_notice(booking, new_status, actor, reason=None):
    """(recipient column, recipient id, message) for the party who didn't act."""
    label = _booking_label(booking)
    why = f" Reason: {reason}" if reason else ""
    if actor == "client":  # a client can only cancel
        return ("provider_id", booking["provider_id"], f"{booking['client_name']} cancelled {label}.{why}")
    messages = {
        "confirmed": f"{booking['provider_name']} confirmed your {label}.",
        "completed": f"{booking['provider_name']} marked your {label} as completed.",
        "cancelled": (f"{booking['provider_name']} declined your {label}."
                      if booking["status"] == "pending"
                      else f"{booking['provider_name']} cancelled your {label}."),
    }
    return ("client_id", booking["client_id"], messages[new_status] + (why if new_status == "cancelled" else ""))


# ---------------------------------------------------------------------------
# Core scoring logic
# ---------------------------------------------------------------------------
def _resolve_location(client_area, lat, lng):
    """(area_name, (lat, lng) or None) for a request. An exact point is checked
    against coverage and labelled with its nearest named area (#72)."""
    if lat is None:
        return client_area, None
    area_row, km = nearest_area(lat, lng, ref["areas"])
    if km > MAX_KM_FROM_NEAREST_AREA:
        raise HTTPException(
            422,
            f"That location is outside the area NaiServe covers: the nearest covered area, "
            f"{area_row.area_name}, is {km:.1f} km away.",
        )
    return str(area_row.area_name), (float(lat), float(lng))


def _area_id_for(area_name):
    areas = ref["areas"]
    return str(areas.loc[areas["area_name"] == area_name, "area_id"].iloc[0])


def _user_entity(cursor, user_id):
    cursor.execute("SELECT role, client_id, provider_id FROM users WHERE user_id = %s", (user_id,))
    return cursor.fetchone()


def _set_saved_location(cursor, role, entity_id, area_id, lat, lng):
    if role == "client":
        cursor.execute(
            "UPDATE clients SET location = ST_SetSRID(ST_MakePoint(%s, %s), 4326), area_id = %s "
            "WHERE client_id = %s",
            (lng, lat, area_id, entity_id),
        )
    else:
        cursor.execute(
            "UPDATE service_providers SET location = ST_SetSRID(ST_MakePoint(%s, %s), 4326), base_area_id = %s "
            "WHERE provider_id = %s",
            (lng, lat, area_id, entity_id),
        )


def _update_provider_cache_location(provider_id, area_name, lat, lng):
    providers = ref["providers"]
    mask = providers["provider_id"] == provider_id
    providers.loc[mask, "lat"] = lat
    providers.loc[mask, "lng"] = lng
    providers.loc[mask, "base_area_name"] = area_name


def _score_provider(client_area, provider_row, time_slot, day_type, client_latlng=None):
    features = build_feature_row(client_area, provider_row, time_slot, day_type, ref, client_latlng=client_latlng)
    X = pd.DataFrame([{k: features[k] for k in MODEL_FEATURES}])
    score = float(pipeline.predict(X)[0])
    return score, features


def _explain_rows(pipe, X, feature_rows):
    """(explanation, factors) per row of X, both read from the model's own
    per-feature contributions (see explain.py), not from fixed rules."""
    factor_rows, _ = feature_contributions(pipe, X)
    return [
        (describe(factors, has_history=f["provider_has_history"], default_traffic=f["traffic_is_default"]), factors)
        for factors, f in zip(factor_rows, feature_rows)
    ]


def _with_comparison(shown):
    """Adds "Behind #1 mainly on: ..." to every provider below the first one
    in the list the client actually sees (after filters and the top_n cut)."""
    if not shown:
        return shown
    top = shown[0].factors
    out = [shown[0]]
    for p in shown[1:]:
        behind = behind_top(p.factors, top) if p.factors and top else None
        out.append(p.model_copy(update={"explanation": f"{p.explanation}. {behind}"}) if behind else p)
    return out


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    return {
        "status": "ok",
        "providers_loaded": len(ref["providers"]) if "providers" in ref else 0,
        "areas_loaded": len(ref["areas"]) if "areas" in ref else 0,
        "availability_loaded": len(ref["availability"]) if "availability" in ref else 0,
    }


@app.get("/admin/overview")
def admin_overview(admin_user_id: str = Depends(require_admin_session)):
    """Live platform and packaged-model evidence for system monitoring."""
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        _require_admin(cursor, admin_user_id)
        cursor.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM bookings),
              (SELECT COUNT(*) FROM bookings WHERE status = 'pending'),
              (SELECT COUNT(*) FROM bookings WHERE status = 'confirmed'),
              (SELECT COUNT(*) FROM bookings WHERE status = 'completed'),
              (SELECT COUNT(*) FROM bookings WHERE status = 'cancelled'),
              (SELECT COUNT(*) FROM service_providers),
              (SELECT COUNT(*) FROM service_providers WHERE is_verified = true),
              (SELECT COUNT(*) FROM service_providers sp
                 LEFT JOIN provider_identity_reviews pir ON pir.provider_id = sp.provider_id
                 WHERE sp.is_verified = false AND pir.provider_id IS NULL),
              (SELECT COUNT(*) FROM provider_identity_reviews WHERE status = 'rejected'),
              (SELECT COUNT(*) FROM booking_reviews),
              (SELECT AVG(rating) FROM booking_reviews)
            """
        )
        row = cursor.fetchone()
    finally:
        conn.close()

    with _retrain_lock:
        retraining = dict(_retrain_state)
    return {
        "platform": {
            "total_bookings": row[0],
            "pending_bookings": row[1],
            "confirmed_bookings": row[2],
            "completed_bookings": row[3],
            "cancelled_bookings": row[4],
            "total_providers": row[5],
            "verified_providers": row[6],
            "pending_verifications": row[7],
            "rejected_verifications": row[8],
            "reviews": row[9],
            "average_review_rating": round(float(row[10]), 2) if row[10] is not None else None,
            "providers_loaded": len(ref.get("providers", [])),
            "areas_loaded": len(ref.get("areas", [])),
        },
        "model": _load_model_metrics(),
        "retraining": retraining,
    }


@app.get("/admin/providers", response_model=list[AdminProviderResponse])
def admin_providers(status: Optional[str] = None, admin_user_id: str = Depends(require_admin_session)):
    if status is not None and status not in ("pending", "approved", "rejected"):
        raise HTTPException(422, "status must be pending, approved or rejected.")
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        _require_admin(cursor, admin_user_id)
        return _fetch_admin_providers(cursor, status=status)
    finally:
        conn.close()


@app.get("/admin/registrations", response_model=list[AdminRegistrationResponse])
def admin_registrations(limit: int = Query(50, ge=1, le=200), admin_user_id: str = Depends(require_admin_session)):
    """Registration history: the most recent accounts, newest first.

    Reads users.created_at, which the database sets on insert. This is not a
    full audit log: logins, failed attempts, changes and deletions are not recorded.
    """
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        _require_admin(cursor, admin_user_id)
        cursor.execute(
            """
            SELECT u.user_id, u.role, COALESCE(c.name, sp.name), u.created_at
            FROM users u
            LEFT JOIN clients c ON c.client_id = u.client_id
            LEFT JOIN service_providers sp ON sp.provider_id = u.provider_id
            ORDER BY u.created_at DESC NULLS LAST, u.user_id DESC
            LIMIT %s
            """,
            (limit,),
        )
        rows = cursor.fetchall()
    finally:
        conn.close()
    return [
        {"user_id": r[0], "role": r[1], "name": r[2], "registered_at": r[3]}
        for r in rows
    ]


@app.patch("/admin/providers/{provider_id}/verification", response_model=AdminProviderResponse)
def review_provider_identity(provider_id: str, req: AdminVerificationUpdate, admin_user_id: str = Depends(require_admin_session)):
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        _require_admin(cursor, admin_user_id)
        providers = _fetch_admin_providers(cursor, provider_id=provider_id)
        if not providers:
            raise HTTPException(404, f"Unknown provider_id: {provider_id}")

        approved = req.decision == "approve"
        review_status = "approved" if approved else "rejected"
        cursor.execute(
            "UPDATE service_providers SET is_verified = %s WHERE provider_id = %s",
            (approved, provider_id),
        )
        cursor.execute(
            """
            INSERT INTO provider_identity_reviews (provider_id, status, reviewed_by, note, reviewed_at)
            VALUES (%s, %s, %s, %s, NOW())
            ON CONFLICT (provider_id) DO UPDATE SET
                status = EXCLUDED.status,
                reviewed_by = EXCLUDED.reviewed_by,
                note = EXCLUDED.note,
                reviewed_at = NOW()
            """,
            (provider_id, review_status, admin_user_id, req.note),
        )
        provider_user = _user_id_for(cursor, "provider_id", provider_id)
        if provider_user:
            outcome = "approved" if approved else "not approved"
            note = f" Note: {req.note}" if req.note else ""
            _insert_notification(cursor, provider_user, f"Your provider identity review was {outcome}.{note}")
        updated = _fetch_admin_providers(cursor, provider_id=provider_id)[0]
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    mask = ref["providers"].provider_id.astype(str) == provider_id
    ref["providers"].loc[mask, "is_verified"] = approved
    return updated


@app.get("/admin/model/retrain/status")
def model_retrain_status(admin_user_id: str = Depends(require_admin_session)):
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        _require_admin(cursor, admin_user_id)
    finally:
        conn.close()
    with _retrain_lock:
        return dict(_retrain_state)


@app.post("/admin/model/retrain", status_code=202)
def trigger_model_retraining(admin_user_id: str = Depends(require_admin_session)):
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        _require_admin(cursor, admin_user_id)
    finally:
        conn.close()

    requested_at = datetime.now(timezone.utc).isoformat()
    with _retrain_lock:
        if _retrain_state["status"] in ("queued", "running"):
            raise HTTPException(409, "A model retraining job is already running.")
        _retrain_state.update(
            status="queued",
            requested_by=admin_user_id,
            requested_at=requested_at,
            completed_at=None,
            message="Retraining request accepted and queued.",
        )
    threading.Thread(target=_run_model_retraining, args=(admin_user_id,), daemon=True).start()
    with _retrain_lock:
        return dict(_retrain_state)


@app.get("/areas", response_model=list[str])
def get_areas():
    if "areas" in ref and "area_name" in ref["areas"].columns:
        return sorted(ref["areas"]["area_name"].dropna().unique().tolist())
    return []


@app.get("/service_types", response_model=list[str])
def get_service_types():
    if "providers" in ref and "service_type" in ref["providers"].columns:
        return sorted(ref["providers"]["service_type"].dropna().unique().tolist())
    return []


@app.get("/time_slots", response_model=list[str])
def get_time_slots():
    return TIME_SLOTS


@app.get("/day_types", response_model=list[str])
def get_day_types():
    return DAY_TYPES


@app.post("/predict", response_model=PredictResponse)
def predict(req: PredictRequest):
    match = ref["providers"].loc[ref["providers"].provider_id == req.provider_id]
    if match.empty:
        raise HTTPException(404, f"Unknown provider_id: {req.provider_id}")
    provider_row = match.iloc[0]

    client_area, client_latlng = _resolve_location(req.client_area, req.client_lat, req.client_lng)
    pipe = pipeline  # one model for score and explanation, even if a retrain swaps it mid-request
    try:
        features = build_feature_row(
            client_area, provider_row, req.time_slot, req.day_type, ref, client_latlng=client_latlng
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    X = pd.DataFrame([{k: features[k] for k in MODEL_FEATURES}])
    score = float(pipe.predict(X)[0])
    [(explanation, factors)] = _explain_rows(pipe, X, [features])

    return PredictResponse(
        provider_id=req.provider_id,
        reliability_score=round(max(0.0, min(1.0, float(score))), 4),
        estimated_travel_min=round(max(4.0, float(features["estimated_travel_min"])), 1),
        distance_km=round(max(0.8, float(features["distance_km"])), 2),
        primary_corridor=features["primary_corridor"],
        explanation=explanation,
        factors=factors,
    )


def _rank_available(req):
    """Every available provider for the request, scored and sorted best-first.
    Raises 404 if none offer the service or none are available."""
    client_area, client_latlng = _resolve_location(req.client_area, req.client_lat, req.client_lng)
    service_target = req.service_type.strip().lower()
    candidates = ref["providers"].loc[
        ref["providers"].service_type.astype(str).str.strip().str.lower() == service_target
    ]
    if candidates.empty:
        candidates = ref["providers"].loc[
            ref["providers"].service_type.astype(str).str.strip().str.lower().str.contains(service_target)
        ]
    if candidates.empty:
        raise HTTPException(404, f"No providers found for service_type: {req.service_type}")

    # Filter to available providers before scoring. Narrow the availability
    # table to these candidates once, instead of scanning every row per provider.
    availability_df = ref.get("availability")
    if availability_df is not None and not availability_df.empty:
        candidate_ids = set(candidates["provider_id"].astype(str))
        availability_df = availability_df.loc[availability_df["provider_id"].astype(str).isin(candidate_ids)]
    available_mask = candidates["provider_id"].apply(
        lambda pid: is_provider_available(pid, req.availability_day, req.time_slot, availability_df)
    )
    available_candidates = candidates.loc[available_mask]

    if available_candidates.empty:
        raise HTTPException(
            404,
            f"Providers exist for service_type '{req.service_type}', but none are available on '{req.availability_day}' for time_slot '{req.time_slot}'."
        )

    # Build every candidate's features (sharing area/traffic lookups), then
    # score them in ONE pipeline.predict call instead of one call per provider:
    # same numbers, ~50x less model overhead on Render's small CPU (#70).
    cache = {}
    scored_rows = []
    for _, provider_row in available_candidates.iterrows():
        try:
            features = build_feature_row(
                client_area, provider_row, req.time_slot, req.day_type, ref,
                cache=cache, client_latlng=client_latlng,
            )
        except ValueError as e:
            print(f"[recommend] Skipping provider_id={provider_row['provider_id']}: {e}")
            continue
        scored_rows.append((provider_row, features))
    if not scored_rows:
        return []
    X = pd.DataFrame([{k: f[k] for k in MODEL_FEATURES} for _, f in scored_rows])
    pipe = pipeline  # one model for scores and explanations, even if a retrain swaps it mid-request
    scores = pipe.predict(X)
    explained = _explain_rows(pipe, X, [f for _, f in scored_rows])

    ranked = []
    for (provider_row, features), score, (explanation, factors) in zip(scored_rows, scores, explained):
        ranked.append(RankedProvider(
            provider_id=str(provider_row["provider_id"]),
            name=str(provider_row["name"]),
            reliability_score=round(max(0.0, min(1.0, float(score))), 4),
            estimated_travel_min=round(max(4.0, float(features["estimated_travel_min"])), 1),
            distance_km=round(max(0.8, float(features["distance_km"])), 2),
            hourly_rate_ksh=int(provider_row["hourly_rate_ksh"]),
            rating=None if pd.isna(provider_row["rating"]) else float(provider_row["rating"]),
            explanation=explanation,
            factors=factors,
            is_new=not features["provider_has_history"],
            is_verified=False if pd.isna(provider_row["is_verified"]) else bool(provider_row["is_verified"]),
        ))

    ranked.sort(key=lambda r: r.reliability_score, reverse=True)
    return ranked


def _apply_filters(ranked, req):
    """Drop providers that fail the request's optional filters (#79), keeping
    the reliability order. Runs on the full ranked list so a match at rank 11+
    is still found. min_rating compares current ratings (live reviews where
    they exist) and excludes providers with no rating at all."""
    if req.max_hourly_rate_ksh is not None:
        ranked = [p for p in ranked if p.hourly_rate_ksh <= req.max_hourly_rate_ksh]
    if req.verified_only:
        ranked = [p for p in ranked if p.is_verified]
    if req.min_rating is not None:
        ranked = [p for p in _current_ratings(ranked) if p.rating is not None and p.rating >= req.min_rating]
    return ranked


@app.post("/recommend", response_model=list[RankedProvider])
def recommend(req: RecommendRequest):
    shown = _apply_filters(_rank_available(req), req)[: req.top_n]
    return _current_ratings(_with_comparison(shown))


@app.post("/recommend/new-providers", response_model=list[RankedProvider])
def recommend_new_providers(req: NewProvidersRequest):
    """Up to `limit` available providers with no job history, for a separate
    "New on NaiServe" section under the main list (#61). With a median
    cold-start prior they rank ~18th-26th and would otherwise never be shown,
    so they could never earn the history that ranks them properly. They are
    listed separately -- not inserted into the ranking -- and the main list's
    scores and order are unchanged."""
    try:
        ranked = _rank_available(req)
    except HTTPException as e:
        if e.status_code == 404:
            return []  # nothing available at all; the main list reports that
        raise
    ranked = _apply_filters(ranked, req)
    shown = {r.provider_id for r in ranked[: req.top_n]}
    return _current_ratings([r for r in ranked if r.is_new and r.provider_id not in shown][: req.limit])


@app.post("/auth/register", response_model=RegisterResponse)
def register(req: RegisterRequest):
    role = req.role.strip().lower()
    if role not in ("client", "provider"):
        raise HTTPException(400, "role must be 'client' or 'provider'.")
    if not req.email.strip() or not EMAIL_PATTERN.match(req.email.strip()):
        raise HTTPException(400, "A valid email is required.")
    if not req.password or len(req.password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")
    if not req.name.strip():
        raise HTTPException(400, "Name is required.")
    if not req.phone.strip():
        raise HTTPException(400, "Phone is required.")
    if (req.lat is None) != (req.lng is None):
        raise HTTPException(400, "Send both lat and lng, or neither.")
    # An exact location wins: the area is derived from it (#72).
    derived_area_id = None
    if req.lat is not None:
        area_name, _ = _resolve_location(None, req.lat, req.lng)
        derived_area_id = _area_id_for(area_name)
    if role == "client" and not (req.area_id or derived_area_id):
        raise HTTPException(400, "A location (lat/lng) or area_id is required for client registration.")
    if role == "provider" and (
        not (req.base_area_id or derived_area_id) or not req.service_type or req.hourly_rate_ksh is None
    ):
        raise HTTPException(
            400, "A base location (lat/lng) or base_area_id, plus service_type and hourly_rate_ksh, "
                 "are required for provider registration."
        )

    email = req.email.strip().lower()
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()

        if _email_exists(cursor, email):
            raise HTTPException(409, "An account with this email already exists.")

        client_id = None
        provider_id = None
        if role == "client":
            client_id = _next_id(cursor, "clients", "client_id", "C")
            _insert_client(
                cursor, client_id, req.name.strip(), derived_area_id or req.area_id, req.phone.strip(), email,
                req.lat, req.lng,
            )
        else:
            provider_id = _next_id(cursor, "service_providers", "provider_id", "P")
            _insert_provider(
                cursor, provider_id, req.name.strip(), derived_area_id or req.base_area_id, req.service_type,
                req.hourly_rate_ksh, req.phone.strip(), req.lat, req.lng,
            )

        user_id = _next_id(cursor, "users", "user_id", "U")
        _insert_user(cursor, user_id, email, _hash_password(req.password), role, client_id, provider_id)

        # Real, event-triggered notification for this signup -- not fabricated content.
        # Booking events (request, confirm, decline, cancel, complete) notify
        # from the /bookings endpoints below.
        welcome_message = (
            f"Welcome to NaiServe, {req.name.strip()}! Ready to request your first service?"
            if role == "client"
            else f"Welcome to NaiServe, {req.name.strip()}! Set your availability so clients can start booking you."
        )
        _insert_notification(cursor, user_id, welcome_message)

        conn.commit()
        if provider_id:
            _add_provider_to_cache(provider_id, req, derived_area_id or req.base_area_id, req.lat, req.lng)
        return RegisterResponse(user_id=user_id, role=role)
    except HTTPException:
        conn.rollback()
        raise
    except psycopg2.errors.UniqueViolation:
        conn.rollback()
        raise HTTPException(409, "An account with this email already exists.")
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, f"Could not complete registration: {e}")
    finally:
        conn.close()


@app.post("/auth/login", response_model=LoginResponse, response_model_exclude_none=True)
def login(req: LoginRequest):
    email = req.email.strip().lower()
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        user = _fetch_user_by_email(cursor, email)
    finally:
        conn.close()

    # Deliberately generic: same error for "no such email" and "wrong password"
    # so a client can't use this endpoint to enumerate registered emails.
    if user is None or not _verify_password(req.password, user["password_hash"]):
        raise HTTPException(401, "Invalid email or password.")

    return LoginResponse(
        user_id=user["user_id"],
        role=user["role"],
        name=user["name"],
        client_id=user["client_id"],
        provider_id=user["provider_id"],
        token=_issue_session_token(user["user_id"], user["role"]),
    )


@app.get("/profile", response_model=ProfileResponse, response_model_exclude_none=True)
def get_profile(user_id: str):
    # user_id alone is the single source of truth for role; a client-supplied
    # role param would be redundant and could drift from what's actually in
    # the DB, so we don't accept/trust one here.
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        profile = _fetch_profile(cursor, user_id)
    finally:
        conn.close()

    if profile is None:
        raise HTTPException(404, f"Unknown user_id: {user_id}")
    return ProfileResponse(**profile)


@app.get("/notifications", response_model=list[NotificationResponse])
def get_notifications(user_id: str):
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        notifications = _fetch_notifications(cursor, user_id)
    finally:
        conn.close()
    return [NotificationResponse(**n) for n in notifications]


@app.patch("/notifications/{notification_id}/read", response_model=NotificationResponse)
def mark_notification_read(notification_id: int):
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        notification = _mark_notification_read(cursor, notification_id)
        conn.commit()
    finally:
        conn.close()

    if notification is None:
        raise HTTPException(404, f"Unknown notification_id: {notification_id}")
    return NotificationResponse(**notification)


@app.post("/bookings", response_model=BookingResponse, status_code=201)
def create_booking(req: BookingCreateRequest):
    match = ref["providers"].loc[ref["providers"].provider_id == req.provider_id]
    if match.empty:
        raise HTTPException(404, f"Unknown provider_id: {req.provider_id}")
    provider_row = match.iloc[0]

    client_area, client_latlng = _resolve_location(req.client_area, req.client_lat, req.client_lng)
    # Exact match only: lookup_area() falls back to a fuzzy/first-row match,
    # which is fine for scoring previews but not for a stored booking.
    if client_area not in set(ref["areas"]["area_name"]):
        raise HTTPException(422, f"Unknown client_area: {client_area}")

    if not is_provider_available(req.provider_id, req.availability_day, req.time_slot, ref.get("availability")):
        raise HTTPException(409, "This provider is not available for that day and time slot.")

    # Recompute rather than trusting a score sent by the browser.
    score, _ = _score_provider(client_area, provider_row, req.time_slot, req.day_type, client_latlng)
    score = round(max(0.0, min(1.0, score)), 3)
    service_type = str(provider_row["service_type"])

    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        if not _client_exists(cursor, req.client_id):
            raise HTTPException(404, f"Unknown client_id: {req.client_id}")

        booking_id = _insert_booking(
            cursor, req.client_id, req.provider_id, service_type, client_area,
            req.time_slot, req.day_type, score,
            *(client_latlng or (None, None)),
            job_date=req.job_date,
            location_details=req.location_details,
        )
        booking = _fetch_booking(cursor, booking_id)

        provider_user = _user_id_for(cursor, "provider_id", req.provider_id)
        if provider_user:
            _insert_notification(
                cursor, provider_user,
                f"New request from {booking['client_name']}: {_booking_label(booking)}.",
            )
        client_user = _user_id_for(cursor, "client_id", req.client_id)
        if client_user:
            _insert_notification(
                cursor, client_user,
                f"Your {_booking_label(booking)} with {booking['provider_name']} was sent and is awaiting confirmation.",
            )

        conn.commit()
        return _booking_for_viewer(booking, "client")
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, f"Could not create booking: {e}")
    finally:
        conn.close()


@app.get("/bookings", response_model=list[BookingResponse])
def list_bookings(client_id: Optional[str] = None, provider_id: Optional[str] = None):
    if (client_id is None) == (provider_id is None):
        raise HTTPException(400, "Pass exactly one of client_id or provider_id.")
    column, value = ("client_id", client_id) if client_id else ("provider_id", provider_id)

    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        bookings = _fetch_bookings(cursor, column, value)
    finally:
        conn.close()
    viewer = "client" if client_id else "provider"
    return [_booking_for_viewer(b, viewer) for b in bookings]


@app.patch("/bookings/{booking_id}/status", response_model=BookingResponse)
def update_booking_status(booking_id: int, req: BookingStatusUpdate):
    actor = req.actor.strip().lower()
    new_status = req.status.strip().lower()
    if actor not in BOOKING_TRANSITIONS:
        raise HTTPException(422, "actor must be 'client' or 'provider'.")

    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        _lock_booking(cursor, booking_id)
        booking = _fetch_booking(cursor, booking_id)
        if booking is None:
            raise HTTPException(404, f"Unknown booking_id: {booking_id}")

        # Guards against UI mistakes, NOT real authorisation: without session
        # tokens anyone can claim any actor_id.
        if booking[f"{actor}_id"] != req.actor_id:
            raise HTTPException(403, f"This booking does not belong to {actor} {req.actor_id}.")

        allowed = BOOKING_TRANSITIONS[actor].get(booking["status"], set())
        if new_status not in allowed:
            raise HTTPException(
                409,
                f"A {actor} cannot change a '{booking['status']}' booking to '{new_status}'"
                + (f" (allowed: {sorted(allowed)})." if allowed else "."),
            )

        cancelling = new_status == "cancelled"
        if req.reason and not cancelling:
            raise HTTPException(422, "A reason can only be given when cancelling a booking.")
        if cancelling and booking["status"] == "confirmed" and not req.reason:
            raise HTTPException(422, "Give a reason when cancelling a confirmed booking.")

        _update_booking_status(cursor, booking_id, new_status,
                               cancelled_by=actor if cancelling else None,
                               reason=req.reason if cancelling else None)
        if new_status in ("cancelled", "completed"):
            # A proposal to move a booking that is over can no longer be answered.
            _resolve_reschedule(cursor, booking_id, "withdrawn")

        column, recipient_id, message = _status_change_notice(booking, new_status, actor, req.reason)
        recipient_user = _user_id_for(cursor, column, recipient_id)
        if recipient_user:
            _insert_notification(cursor, recipient_user, message)

        updated = _fetch_booking(cursor, booking_id)
        conn.commit()
        return _booking_for_viewer(updated, actor)
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _reschedulable_booking(cursor, booking_id, actor, actor_id):
    """Lock and return a booking the actor may reschedule, or raise."""
    if actor not in BOOKING_TRANSITIONS:
        raise HTTPException(422, "actor must be 'client' or 'provider'.")
    _lock_booking(cursor, booking_id)
    booking = _fetch_booking(cursor, booking_id)
    if booking is None:
        raise HTTPException(404, f"Unknown booking_id: {booking_id}")
    # Same prototype ownership check as status updates, NOT session auth.
    if booking[f"{actor}_id"] != actor_id:
        raise HTTPException(403, f"This booking does not belong to {actor} {actor_id}.")
    if booking["status"] not in ("pending", "confirmed"):
        raise HTTPException(409, f"A '{booking['status']}' booking cannot be rescheduled.")
    return booking


def _notify_counterpart(cursor, booking, actor, message):
    """Notify the party who is not `actor`, if they have an account."""
    column = "provider_id" if actor == "client" else "client_id"
    recipient = _user_id_for(cursor, column, booking[column])
    if recipient:
        _insert_notification(cursor, recipient, message)


@app.post("/bookings/{booking_id}/reschedule", response_model=BookingResponse, status_code=201)
def propose_reschedule(booking_id: int, req: RescheduleProposal):
    actor = req.actor.strip().lower()
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        booking = _reschedulable_booking(cursor, booking_id, actor, req.actor_id)
        if booking.get("reschedule"):
            raise HTTPException(409, "This booking already has a reschedule request waiting for an answer.")
        if (req.job_date, req.time_slot) == (booking.get("job_date"), booking["time_slot"]):
            raise HTTPException(422, "That is the booking's current date and time slot.")
        if not is_provider_available(booking["provider_id"], req.job_date.strftime("%A"), req.time_slot,
                                     ref.get("availability")):
            raise HTTPException(409, "This provider is not available for that day and time slot.")

        _insert_reschedule(cursor, booking_id, actor, req.job_date, req.time_slot,
                           booking.get("job_date"), booking["time_slot"])
        name = booking[f"{actor}_name"]
        _notify_counterpart(
            cursor, booking, actor,
            f"{name} asked to move {_booking_label(booking)} to {_when_label(req.time_slot, req.job_date)}. "
            f"Accept or decline it in your bookings.",
        )
        updated = _fetch_booking(cursor, booking_id)
        conn.commit()
        return _booking_for_viewer(updated, actor)
    except psycopg2.errors.UniqueViolation:
        conn.rollback()
        raise HTTPException(409, "This booking already has a reschedule request waiting for an answer.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.patch("/bookings/{booking_id}/reschedule", response_model=BookingResponse)
def answer_reschedule(booking_id: int, req: RescheduleDecision):
    actor = req.actor.strip().lower()
    decision = req.decision.strip().lower()
    if decision not in ("accept", "decline", "withdraw"):
        raise HTTPException(422, "decision must be 'accept', 'decline' or 'withdraw'.")

    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        booking = _reschedulable_booking(cursor, booking_id, actor, req.actor_id)
        proposal = booking.get("reschedule")
        if not proposal:
            raise HTTPException(409, "This booking has no reschedule request waiting for an answer.")
        own = proposal["proposed_by"] == actor
        if decision == "withdraw" and not own:
            raise HTTPException(403, "Only the party who asked to reschedule can withdraw the request.")
        if decision != "withdraw" and own:
            raise HTTPException(403, "The other party has to answer your reschedule request.")

        name = booking[f"{actor}_name"]
        label = _booking_label(booking)
        new_when = _when_label(proposal["time_slot"], proposal["job_date"])
        if decision == "accept":
            # Checked again: time has passed and availability may have changed.
            if proposal["job_date"] < _today_in_nairobi():
                raise HTTPException(409, "The proposed date has passed. Decline it and ask for a new one.")
            try:
                _check_job_time_slot(proposal["job_date"], proposal["time_slot"])
            except ValueError as exc:
                raise HTTPException(409, f"{exc} Decline it and ask for a new one.") from exc
            if not is_provider_available(booking["provider_id"], proposal["job_date"].strftime("%A"),
                                         proposal["time_slot"], ref.get("availability")):
                raise HTTPException(409, "This provider is no longer available for that day and time slot.")
            match = ref["providers"].loc[ref["providers"].provider_id == booking["provider_id"]]
            if match.empty:
                raise HTTPException(404, f"Unknown provider_id: {booking['provider_id']}")
            # The context changed, so the stored prediction is recomputed for it.
            day_type = _day_type_of(proposal["job_date"])
            latlng = ((booking["client_lat"], booking["client_lng"])
                      if booking.get("client_lat") is not None else None)
            score, _ = _score_provider(booking["client_area"], match.iloc[0], proposal["time_slot"],
                                       day_type, latlng)
            _move_booking(cursor, booking_id, proposal["job_date"], proposal["time_slot"], day_type,
                          round(max(0.0, min(1.0, score)), 3))
            _resolve_reschedule(cursor, booking_id, "accepted")
            message = f"{name} accepted your request: {label} is now {new_when}."
        elif decision == "decline":
            _resolve_reschedule(cursor, booking_id, "declined")
            message = f"{name} declined your request to move {label} to {new_when}. The booking is unchanged."
        else:
            _resolve_reschedule(cursor, booking_id, "withdrawn")
            message = f"{name} withdrew the request to move {label} to {new_when}. The booking is unchanged."

        _notify_counterpart(cursor, booking, actor, message)
        updated = _fetch_booking(cursor, booking_id)
        conn.commit()
        return _booking_for_viewer(updated, actor)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.post("/bookings/{booking_id}/review", response_model=BookingResponse, status_code=201)
def create_booking_review(booking_id: int, req: ReviewCreateRequest):
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        _lock_booking(cursor, booking_id)
        booking = _fetch_booking(cursor, booking_id)
        if booking is None:
            raise HTTPException(404, f"Unknown booking_id: {booking_id}")
        # Same prototype ownership check as status updates, NOT session auth.
        if booking["client_id"] != req.client_id:
            raise HTTPException(403, "This booking does not belong to this client.")
        if booking["status"] != "completed":
            raise HTTPException(409, "Only completed bookings can be reviewed.")
        if booking["review"] is not None:
            raise HTTPException(409, "This booking already has a review.")

        # Serialise different bookings reviewing the same provider. The next
        # statement sees the previous transaction's committed review before
        # recomputing the average (READ COMMITTED), avoiding lost updates.
        cursor.execute("SELECT provider_id FROM service_providers WHERE provider_id = %s FOR UPDATE",
                       (booking["provider_id"],))
        cursor.execute(
            "INSERT INTO booking_reviews (booking_id, rating, comment) VALUES (%s, %s, %s)",
            (booking_id, req.rating, req.comment),
        )
        cursor.execute(
            """
            UPDATE service_providers SET rating = (
                SELECT ROUND(AVG(r.rating), 1) FROM booking_reviews r
                JOIN bookings b ON b.booking_id = r.booking_id WHERE b.provider_id = %s
            ) WHERE provider_id = %s
            """, (booking["provider_id"], booking["provider_id"]),
        )
        recipient = _user_id_for(cursor, "provider_id", booking["provider_id"])
        if recipient:
            _insert_notification(cursor, recipient,
                                 f"New {req.rating}/5 review for booking #{booking_id}. View it in your jobs.")
        updated = _fetch_booking(cursor, booking_id)
        conn.commit()
        return _booking_for_viewer(updated, "client")
    except psycopg2.errors.UniqueViolation:
        conn.rollback()
        raise HTTPException(409, "This booking already has a review.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Provider availability
# ---------------------------------------------------------------------------
DAYS_OF_WEEK = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class AvailabilitySlot(BaseModel):
    day_of_week: str
    start_time: str
    end_time: str

    @field_validator("day_of_week")
    @classmethod
    def _day(cls, v):
        day = v.strip().capitalize()
        if day not in DAYS_OF_WEEK:
            raise ValueError(f"day_of_week must be one of {DAYS_OF_WEEK}")
        return day

    @field_validator("start_time", "end_time")
    @classmethod
    def _time(cls, v):
        v = v.strip()
        if not _TIME_PATTERN.match(v):
            raise ValueError("times must be HH:MM (24-hour)")
        return v

    @field_validator("end_time")
    @classmethod
    def _order(cls, v, info):
        start = info.data.get("start_time")
        if start is not None and start >= v:
            raise ValueError("start_time must be before end_time")
        return v


class AvailabilityUpdate(BaseModel):
    slots: list[AvailabilitySlot]

    @field_validator("slots")
    @classmethod
    def _unique_days(cls, slots):
        days = [s.day_of_week for s in slots]
        if len(days) != len(set(days)):
            raise ValueError("at most one slot per day_of_week")
        return slots


def _provider_exists(cursor, provider_id):
    cursor.execute("SELECT 1 FROM service_providers WHERE provider_id = %s", (provider_id,))
    return cursor.fetchone() is not None


def _fetch_availability(cursor, provider_id):
    cursor.execute(
        """
        SELECT day_of_week, to_char(start_time, 'HH24:MI'), to_char(end_time, 'HH24:MI')
        FROM provider_availability WHERE provider_id = %s
        """,
        (provider_id,),
    )
    rows = [{"day_of_week": r[0], "start_time": r[1], "end_time": r[2]} for r in cursor.fetchall()]
    return sorted(rows, key=lambda r: DAYS_OF_WEEK.index(r["day_of_week"]) if r["day_of_week"] in DAYS_OF_WEEK else 99)


def _replace_availability(cursor, provider_id, slots):
    cursor.execute("DELETE FROM provider_availability WHERE provider_id = %s", (provider_id,))
    for s in slots:
        cursor.execute(
            """
            INSERT INTO provider_availability (provider_id, day_of_week, start_time, end_time)
            VALUES (%s, %s, %s, %s)
            """,
            (provider_id, s["day_of_week"], s["start_time"], s["end_time"]),
        )


def _refresh_availability_cache(provider_id, slots):
    """Keep the in-memory availability table (loaded once at startup) in sync so
    /recommend and POST /bookings see the change without a restart."""
    current = ref.get("availability")
    if current is None:
        current = pd.DataFrame(columns=["provider_id", "day_of_week", "start_time", "end_time"])
    kept = current.loc[current["provider_id"].astype(str) != str(provider_id)]
    new_rows = pd.DataFrame(
        [{"provider_id": provider_id, **s} for s in slots],
        columns=["provider_id", "day_of_week", "start_time", "end_time"],
    )
    ref["availability"] = pd.concat([kept, new_rows], ignore_index=True)


@app.get("/providers/{provider_id}/availability", response_model=list[AvailabilitySlot])
def get_provider_availability(provider_id: str):
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        if not _provider_exists(cursor, provider_id):
            raise HTTPException(404, f"Unknown provider_id: {provider_id}")
        return _fetch_availability(cursor, provider_id)
    finally:
        conn.close()


@app.put("/providers/{provider_id}/availability", response_model=list[AvailabilitySlot])
def put_provider_availability(provider_id: str, req: AvailabilityUpdate):
    slots = sorted(
        (s.model_dump() for s in req.slots), key=lambda s: DAYS_OF_WEEK.index(s["day_of_week"])
    )
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        if not _provider_exists(cursor, provider_id):
            raise HTTPException(404, f"Unknown provider_id: {provider_id}")
        _replace_availability(cursor, provider_id, slots)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _refresh_availability_cache(provider_id, slots)
    return slots


@app.get("/locate", response_model=LocateResponse)
def locate(lat: float, lng: float):
    """Nearest named area for an exact point and whether it is covered, so the
    UI can label a location before it is used (#72)."""
    area_row, km = nearest_area(lat, lng, ref["areas"])
    return LocateResponse(
        area_id=str(area_row.area_id), area_name=str(area_row.area_name),
        distance_km=round(km, 2), covered=km <= MAX_KM_FROM_NEAREST_AREA,
    )


@app.put("/profile/location", response_model=ProfileResponse, response_model_exclude_none=True)
def update_saved_location(user_id: str, req: LocationUpdate):
    """Save a client's home or a provider's base location (#72). The named
    area is re-derived so labels and the area fallback stay consistent."""
    area_name, _ = _resolve_location(None, req.lat, req.lng)
    area_id = _area_id_for(area_name)
    conn = _get_db_connection()
    try:
        cursor = conn.cursor()
        user = _user_entity(cursor, user_id)
        if user is None:
            raise HTTPException(404, f"Unknown user_id: {user_id}")
        role, client_id, provider_id = user
        if role not in ("client", "provider"):
            raise HTTPException(400, "Only clients and providers have a saved location.")
        _set_saved_location(cursor, role, client_id or provider_id, area_id, req.lat, req.lng)
        profile = _fetch_profile(cursor, user_id)
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()
    if role == "provider":
        _update_provider_cache_location(provider_id, area_name, req.lat, req.lng)
    return ProfileResponse(**profile)
