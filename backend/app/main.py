import hashlib
import json
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, EmailStr, Field
from pwdlib import PasswordHash
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, create_engine, select, func, or_
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./aster-dev.db")
SESSION_TTL_HOURS = int(os.getenv("SESSION_TTL_HOURS", "24"))
COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"
SESSION_COOKIE_SAMESITE = os.getenv(
    "SESSION_COOKIE_SAMESITE", "none" if COOKIE_SECURE else "lax"
).strip().lower()
if SESSION_COOKIE_SAMESITE not in {"lax", "strict", "none"}:
    raise RuntimeError("SESSION_COOKIE_SAMESITE must be lax, strict, or none")
if SESSION_COOKIE_SAMESITE == "none" and not COOKIE_SECURE:
    raise RuntimeError("SESSION_COOKIE_SAMESITE=none requires SESSION_COOKIE_SECURE=true")
SESSION_COOKIE_NAME = "__Host-AsterSession" if COOKIE_SECURE else "AsterSession"
ALLOWED_ORIGINS = [
    x.strip() for x in os.getenv(
        "ALLOWED_ORIGINS",
        "https://appassets.androidplatform.net,https://asterfinancials.com,https://www.asterfinancials.com",
    ).split(",") if x.strip()
]
CSRF_HEADER = "X-Aster-CSRF"
password_hash = PasswordHash.recommended()

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

class Base(DeclarativeBase): pass

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(String(32), default="active")
    kyc_status: Mapped[str] = mapped_column(String(32), default="unverified")
    referral_code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class SessionToken(Base):
    __tablename__ = "sessions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    csrf_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Wallet(Base):
    __tablename__ = "wallets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    available: Mapped[Decimal] = mapped_column(Numeric(28, 8), default=0)
    invested: Mapped[Decimal] = mapped_column(Numeric(28, 8), default=0)
    pending: Mapped[Decimal] = mapped_column(Numeric(28, 8), default=0)

class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    key: Mapped[str] = mapped_column(String(128))
    endpoint: Mapped[str] = mapped_column(String(120))
    response_status: Mapped[int] = mapped_column(Integer)
    response_body: Mapped[str] = mapped_column(String(4000))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    __table_args__ = (UniqueConstraint("user_id", "key", "endpoint", name="uq_idempotency_user_key_endpoint"),)

class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    amount: Mapped[Decimal] = mapped_column(Numeric(28, 8))
    currency: Mapped[str] = mapped_column(String(16), default="USDT")
    reference: Mapped[str] = mapped_column(String(80), index=True)
    status: Mapped[str] = mapped_column(String(24), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class LedgerTransaction(Base):
    __tablename__ = "ledger_transactions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reference: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    currency: Mapped[str] = mapped_column(String(16), default="USDT")
    status: Mapped[str] = mapped_column(String(24), default="posted")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class LedgerPosting(Base):
    __tablename__ = "ledger_postings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_id: Mapped[int] = mapped_column(ForeignKey("ledger_transactions.id"), index=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    account: Mapped[str] = mapped_column(String(64), index=True)
    debit: Mapped[Decimal] = mapped_column(Numeric(28, 8), default=0)
    credit: Mapped[Decimal] = mapped_column(Numeric(28, 8), default=0)
    currency: Mapped[str] = mapped_column(String(16), default="USDT")

def post_double_entry(dbs: Session, *, user_id: int, reference: str, amount: Decimal, debit_account: str, credit_account: str, currency: str = "USDT") -> None:
    if amount <= 0:
        raise ValueError("Ledger amount must be positive")
    tx = LedgerTransaction(reference=reference, currency=currency, status="posted")
    dbs.add(tx)
    dbs.flush()
    dbs.add(LedgerPosting(transaction_id=tx.id, user_id=user_id, account=debit_account, debit=amount, credit=Decimal("0"), currency=currency))
    dbs.add(LedgerPosting(transaction_id=tx.id, user_id=user_id, account=credit_account, debit=Decimal("0"), credit=amount, currency=currency))

def transfer_wallet_balance(dbs: Session, *, user_id: int, amount: Decimal, source: str, destination: str, reference: str) -> None:
    if amount <= 0:
        raise HTTPException(400, "Amount must be positive")
    w = dbs.scalar(select(Wallet).where(Wallet.user_id == user_id).with_for_update())
    if not w:
        raise HTTPException(404, "Wallet not found")
    balances = ledger_account_balances(dbs, user_id)
    available = balances.get(source, Decimal("0"))
    if available < amount:
        raise HTTPException(409, "Insufficient available balance")
    post_double_entry(dbs, user_id=user_id, reference=reference, amount=amount,
                      debit_account=destination, credit_account=source)


class AutoInvest(Base):
    __tablename__ = "autoinvest"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    strategy: Mapped[str] = mapped_column(String(40))
    amount: Mapped[Decimal] = mapped_column(Numeric(28, 8))
    duration_weeks: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))



class ValuationSource(Base):
    __tablename__ = "valuation_sources"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    strategy: Mapped[str] = mapped_column(String(40), unique=True)
    provider: Mapped[str] = mapped_column(String(80))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

class StrategyValuation(Base):
    __tablename__ = "strategy_valuations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    autoinvest_id: Mapped[int] = mapped_column(ForeignKey("autoinvest.id"), index=True)
    value: Mapped[Decimal] = mapped_column(Numeric(28, 8))
    source: Mapped[str] = mapped_column(String(40), default="server")
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(160))
    body: Mapped[str] = mapped_column(String(1000))
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))



class AuthToken(Base):
    __tablename__ = "auth_tokens"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    purpose: Mapped[str] = mapped_column(String(32), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class EmailVerification(Base):
    __tablename__ = "email_verifications"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Referral(Base):
    __tablename__ = "referrals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    referrer_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    referred_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    bonus_rate: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0.1500"))
    pending_bonus: Mapped[Decimal] = mapped_column(Numeric(28, 8), default=0)
    paid_bonus: Mapped[Decimal] = mapped_column(Numeric(28, 8), default=0)
    status: Mapped[str] = mapped_column(String(24), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

def accrue_referral_commissions(
    dbs: Session,
    *,
    depositing_user_id: int,
    deposit_amount: Decimal,
    source_reference: str,
) -> list[dict[str, str]]:
    """Record nine-level referral rewards as pending liabilities, never spendable wallet funds."""
    from decimal import ROUND_DOWN

    rates = [Decimal("10"), Decimal("3"), Decimal("2"), Decimal("1"),
             Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1")]
    current_user_id = depositing_user_id
    visited = {depositing_user_id}
    accrued: list[dict[str, str]] = []
    quantum = Decimal("0.00000001")

    for level, rate in enumerate(rates, start=1):
        link = dbs.scalar(
            select(Referral).where(Referral.referred_user_id == current_user_id).with_for_update()
        )
        if not link:
            break
        recipient_id = link.referrer_user_id
        if recipient_id in visited:
            break
        visited.add(recipient_id)

        bonus = (deposit_amount * rate / Decimal("100")).quantize(quantum, rounding=ROUND_DOWN)
        if bonus > 0:
            digest_ref = hashlib.sha256(
                f"{source_reference}:{recipient_id}:{level}".encode()
            ).hexdigest()[:40]
            commission_ref = f"REF-{digest_ref}"
            existing = dbs.scalar(select(LedgerEntry).where(
                LedgerEntry.user_id == recipient_id,
                LedgerEntry.reference == commission_ref,
            ))
            if not existing:
                link.pending_bonus += bonus
                dbs.add(LedgerEntry(
                    user_id=recipient_id,
                    kind="referral_bonus",
                    amount=bonus,
                    reference=commission_ref,
                    currency="USDT",
                    status="pending",
                ))
                dbs.add(Notification(
                    user_id=recipient_id,
                    title="Referral reward pending review",
                    body=f"A {rate}% referral reward of {bonus} USDT was recorded as pending. It is not yet withdrawable.",
                ))
                dbs.add(AuditEvent(
                    user_id=recipient_id,
                    event_type="referral_reward_pending",
                    metadata_json=json.dumps({
                        "level": level,
                        "rate_percent": str(rate),
                        "amount": str(bonus),
                        "source_reference": source_reference[:160],
                    }),
                ))
                accrued.append({"level": str(level), "user_id": str(recipient_id), "amount": str(bonus)})

        current_user_id = recipient_id

    return accrued


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(80), index=True)
    metadata_json: Mapped[str] = mapped_column(String(4000), default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

from app.funding import DepositIntent, WithdrawalRequest, ProviderEvent

if os.getenv("ASTER_SKIP_CREATE_ALL", "false").lower() != "true":
    Base.metadata.create_all(engine)

# Production deployments use versioned migrations; create_all is only a local bootstrap.

app = FastAPI(title="Aster Financials API", version="0.4.0")
if ALLOWED_ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS, allow_credentials=True,
                       allow_methods=["GET","POST","PATCH","DELETE","OPTIONS"],
                       allow_headers=["Content-Type","X-Aster-CSRF","Idempotency-Key","X-Aster-Admin-Key","Authorization"])
allowed_hosts = [x.strip() for x in os.getenv("ALLOWED_HOSTS", "").split(",") if x.strip()]
if allowed_hosts:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=128)
    referral_code: Optional[str] = None

class LoginIn(BaseModel):
    email: EmailStr
    password: str

class AutoInvestIn(BaseModel):
    strategy: str = Field(pattern="^(Core Crypto|Global FX|core-crypto|global-fx)$")
    amount: Decimal = Field(gt=0, le=50000)
    # Kept for backwards compatibility with older APKs; the current product
    # does not expose a member-facing duration selector.
    duration_weeks: int = Field(default=8, ge=1, le=104)


MAX_VALUATION_AGE_SECONDS = int(os.getenv("MAX_VALUATION_AGE_SECONDS", "300"))

def validate_valuation(value: Decimal, as_of: datetime) -> None:
    if value < Decimal("0"):
        raise HTTPException(400, "Valuation cannot be negative")
    age = (datetime.now(timezone.utc) - utc_datetime(as_of)).total_seconds()
    if age < -30:
        raise HTTPException(400, "Valuation timestamp is in the future")
    if age > MAX_VALUATION_AGE_SECONDS:
        raise HTTPException(409, "Valuation is stale")


def db():
    with SessionLocal() as s:
        yield s

def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()

def utc_datetime(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value

def issue_session(response: Response, dbs: Session, user_id: int) -> str:
    raw = secrets.token_urlsafe(48)
    csrf = secrets.token_urlsafe(32)
    dbs.add(SessionToken(user_id=user_id, token_hash=digest(raw), csrf_hash=digest(csrf),
                         expires_at=datetime.now(timezone.utc)+timedelta(hours=SESSION_TTL_HOURS)))
    dbs.commit()
    response.set_cookie(SESSION_COOKIE_NAME, raw, httponly=True, secure=COOKIE_SECURE,
                        samesite=SESSION_COOKIE_SAMESITE, path="/",
                        max_age=SESSION_TTL_HOURS*3600)
    response.set_cookie("AsterCSRF", csrf, httponly=False, secure=COOKIE_SECURE,
                        samesite=SESSION_COOKIE_SAMESITE, path="/",
                        max_age=SESSION_TTL_HOURS*3600)
    return csrf

def current_user(session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
                 dbs: Session = Depends(db)):
    if not session_cookie:
        raise HTTPException(status_code=401, detail="Authentication required")
    row = dbs.scalar(select(SessionToken).where(SessionToken.token_hash==digest(session_cookie)))
    if not row or utc_datetime(row.expires_at) < datetime.now(timezone.utc):
        raise HTTPException(status_code=401, detail="Session expired")
    user = dbs.get(User, row.user_id)
    if not user or user.status != "active":
        raise HTTPException(status_code=403, detail="Account unavailable")
    return user

def require_idempotency_key(
    key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    if not key or len(key) < 16 or len(key) > 128:
        raise HTTPException(status_code=400, detail="A valid Idempotency-Key is required")
    return key

def require_csrf(session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
                 csrf_cookie: Optional[str] = Cookie(default=None, alias="AsterCSRF"),
                 csrf_header: Optional[str] = Header(default=None, alias=CSRF_HEADER),
                 dbs: Session = Depends(db)):
    if not session_cookie or not csrf_cookie or not csrf_header or not hmac.compare_digest(csrf_cookie, csrf_header):
        raise HTTPException(status_code=403, detail="CSRF validation failed")
    row = dbs.scalar(select(SessionToken).where(SessionToken.token_hash==digest(session_cookie)))
    if not row or not hmac.compare_digest(row.csrf_hash, digest(csrf_cookie)):
        raise HTTPException(status_code=403, detail="CSRF validation failed")

@app.get("/health")
def health(): return {"ok": True, "service": "aster-api"}

class EmailVerifyIn(BaseModel):
    token: str = Field(min_length=20, max_length=256)

@app.post("/v1/auth/email-verification/request")
def email_verification_request(user: User = Depends(current_user), dbs: Session = Depends(db)):
    if user.status != "active": raise HTTPException(403, "Account unavailable")
    raw = make_token()
    dbs.add(EmailVerification(user_id=user.id, token_hash=digest(raw), expires_at=datetime.now(timezone.utc)+timedelta(hours=24)))
    dbs.add(AuditEvent(user_id=user.id, event_type="email_verification_requested"))
    dbs.commit()
    result = {"ok": True, "message": "Verification instructions are queued for delivery."}
    if os.getenv("ASTER_EXPOSE_DEV_VERIFY_TOKEN", "false").lower() == "true": result["dev_token"] = raw
    return result

@app.post("/v1/auth/email-verification/confirm")
def email_verification_confirm(body: EmailVerifyIn, user: User = Depends(current_user), dbs: Session = Depends(db)):
    row = dbs.scalar(select(EmailVerification).where(EmailVerification.token_hash == digest(body.token), EmailVerification.user_id == user.id))
    if not row or row.verified_at or utc_datetime(row.expires_at) < datetime.now(timezone.utc): raise HTTPException(400, "Invalid or expired verification token")
    row.verified_at = datetime.now(timezone.utc)
    user.kyc_status = user.kyc_status if user.kyc_status != "unverified" else "email_verified"
    dbs.add(AuditEvent(user_id=user.id, event_type="email_verified")); dbs.commit()
    return {"ok": True, "email_verified": True}

@app.get("/v1/production/status")
def production_status():
    funding_name = os.getenv("ASTER_FUNDING_PROVIDER", "aster-treasury").strip().lower()
    funding_secret_ready = len(os.getenv("ASTER_FUNDING_WEBHOOK_SECRET", "")) >= 32
    withdrawal_mode = os.getenv("ASTER_WITHDRAWAL_PROVIDER", "dry-run").strip().lower()
    tron_enabled = os.getenv("ASTER_TRON_ENABLED", "false").strip().lower() == "true"
    return {
        "api": "ready",
        "database": "configured" if os.getenv("DATABASE_URL", "").startswith("postgresql") else "local-development-fallback",
        "funding_provider": funding_name not in {"", "aster", "aster-treasury"} and funding_secret_ready,
        "blockchain_bep20_rpc": bool(os.getenv("ASTER_BSC_RPC_URL")),
        "blockchain_trc20_api": tron_enabled and bool(os.getenv("ASTER_TRON_API_URL")),
        "email_provider": False,
        "auto_invest_execution_provider": False,
        "withdrawal_provider_mode": withdrawal_mode,
        "live_withdrawals_enabled": False,
        "valuation_provider": False,
        "push_provider": False,
        "kyc_aml_provider": False,
        "production_ready": False,
        "note": "Provider presence is not proof of approval. Live investment execution, valuation, and payout remain disabled until reviewed adapters and staging verification are installed."
    }

@app.get("/v1/admin/treasury/summary")
def admin_treasury_summary(x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"), dbs: Session = Depends(db)):
    expected = os.getenv("ASTER_ADMIN_API_KEY", "")
    if len(expected) < 32 or not x_aster_admin_key or not hmac.compare_digest(expected, x_aster_admin_key): raise HTTPException(403, "Admin authorization required")
    deposits = dbs.execute(select(DepositIntent.status, func.count(DepositIntent.id)).group_by(DepositIntent.status)).all()
    withdrawals = dbs.execute(select(WithdrawalRequest.status, func.count(WithdrawalRequest.id)).group_by(WithdrawalRequest.status)).all()
    events = dbs.execute(select(ProviderEvent.status, func.count(ProviderEvent.id)).group_by(ProviderEvent.status)).all()
    return {"deposits": {s:int(n) for s,n in deposits}, "withdrawals": {s:int(n) for s,n in withdrawals}, "provider_events": {s:int(n) for s,n in events}, "treasury_networks": ["BEP20","TRC20"], "withdrawal_networks": ["BEP20"]}


@app.post("/v1/auth/register", status_code=201)
def register(body: RegisterIn, response: Response, dbs: Session = Depends(db)):
    email = body.email.lower()
    if dbs.scalar(select(User).where(User.email==email)):
        raise HTTPException(409, "Account already exists")
    user = User(email=email, password_hash=password_hash.hash(body.password),
                referral_code="ASTER-"+secrets.token_hex(4).upper())
    dbs.add(user); dbs.flush()
    if body.referral_code:
        referrer = dbs.scalar(select(User).where(User.referral_code == body.referral_code.strip().upper()))
        if referrer and referrer.id != user.id: dbs.add(Referral(referrer_user_id=referrer.id, referred_user_id=user.id))
    dbs.add(Wallet(user_id=user.id))
    dbs.commit()
    csrf = issue_session(response, dbs, user.id)
    return {"id": user.id, "email": user.email, "kyc_status": user.kyc_status, "csrf_token": csrf}

@app.post("/v1/auth/login")
def login(body: LoginIn, response: Response, dbs: Session = Depends(db)):
    user = dbs.scalar(select(User).where(User.email==body.email.lower()))
    if not user or not password_hash.verify(body.password, user.password_hash):
        raise HTTPException(401, "Invalid credentials")
    csrf = issue_session(response, dbs, user.id)
    return {"id": user.id, "email": user.email, "kyc_status": user.kyc_status, "csrf_token": csrf}

@app.post("/v1/auth/logout")
def logout(response: Response, session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE_NAME),
           dbs: Session = Depends(db)):
    if session_cookie:
        row = dbs.scalar(select(SessionToken).where(SessionToken.token_hash==digest(session_cookie)))
        if row: dbs.delete(row); dbs.commit()
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    response.delete_cookie("AsterCSRF", path="/")
    return {"ok": True}

@app.get("/v1/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "status": user.status, "kyc_status": user.kyc_status, "referral_code": user.referral_code}


class PasswordResetIn(BaseModel):
    email: EmailStr

class PasswordResetConfirmIn(BaseModel):
    token: str = Field(min_length=20, max_length=256)
    password: str = Field(min_length=12, max_length=128)

def make_token() -> str:
    return secrets.token_urlsafe(48)

def create_auth_token(dbs: Session, user_id: int, purpose: str, ttl_hours: int = 1) -> str:
    raw = make_token()
    dbs.add(AuthToken(user_id=user_id, token_hash=digest(raw), purpose=purpose, expires_at=datetime.now(timezone.utc)+timedelta(hours=ttl_hours)))
    return raw

@app.post("/v1/auth/password-reset/request")
def password_reset_request(body: PasswordResetIn, dbs: Session = Depends(db)):
    user = dbs.scalar(select(User).where(User.email == body.email.lower()))
    if not user:
        return {"ok": True, "message": "If the account exists, reset instructions will be sent."}
    token = create_auth_token(dbs, user.id, "password_reset", 1)
    dbs.add(AuditEvent(user_id=user.id, event_type="password_reset_requested", metadata_json=json.dumps({"delivery":"provider_required"})))
    dbs.commit()
    if os.getenv("ASTER_EXPOSE_DEV_RESET_TOKEN", "false").lower() == "true":
        return {"ok": True, "dev_token": token}
    return {"ok": True, "message": "If the account exists, reset instructions will be sent."}

@app.post("/v1/auth/password-reset/confirm")
def password_reset_confirm(body: PasswordResetConfirmIn, response: Response, dbs: Session = Depends(db)):
    row = dbs.scalar(select(AuthToken).where(AuthToken.token_hash == digest(body.token), AuthToken.purpose == "password_reset"))
    if not row or row.used_at or utc_datetime(row.expires_at) < datetime.now(timezone.utc): raise HTTPException(400, "Invalid or expired reset token")
    user = dbs.get(User, row.user_id)
    if not user or user.status != "active": raise HTTPException(403, "Account unavailable")
    user.password_hash = password_hash.hash(body.password); row.used_at = datetime.now(timezone.utc)
    dbs.query(SessionToken).filter(SessionToken.user_id == user.id).delete(synchronize_session=False)
    dbs.add(AuditEvent(user_id=user.id, event_type="password_reset_completed")); dbs.commit()
    response.delete_cookie(SESSION_COOKIE_NAME, path="/"); response.delete_cookie("AsterCSRF", path="/")
    return {"ok": True}

@app.get("/v1/security/sessions")
def security_sessions(user: User = Depends(current_user), dbs: Session = Depends(db)):
    rows = dbs.scalars(select(SessionToken).where(SessionToken.user_id == user.id).order_by(SessionToken.created_at.desc())).all()
    return [{"id":r.id,"created_at":r.created_at,"expires_at":r.expires_at} for r in rows]

@app.delete("/v1/security/sessions/{session_id}")
def revoke_session(session_id: int, user: User = Depends(current_user), dbs: Session = Depends(db), _: None = Depends(require_csrf)):
    row = dbs.scalar(select(SessionToken).where(SessionToken.id == session_id, SessionToken.user_id == user.id))
    if not row: raise HTTPException(404, "Session not found")
    dbs.delete(row); dbs.add(AuditEvent(user_id=user.id, event_type="session_revoked", metadata_json=json.dumps({"session_id":session_id}))); dbs.commit()
    return {"ok": True}

@app.get("/v1/referrals")
def referrals(user: User = Depends(current_user), dbs: Session = Depends(db)):
    rows = dbs.scalars(select(Referral).where(Referral.referrer_user_id == user.id).order_by(Referral.id.desc())).all()
    rates = [10, 3, 2, 1, 1, 1, 1, 1, 1]
    return {
        "code": user.referral_code,
        "rate": "21% across up to 9 levels",
        "rate_schedule": [{"level": level, "rate_percent": rate} for level, rate in enumerate(rates, start=1)],
        "policy_total_percent": sum(rates),
        "count": len(rows),
        "pending_bonus": str(sum((r.pending_bonus for r in rows), Decimal("0"))),
        "paid_bonus": str(sum((r.paid_bonus for r in rows), Decimal("0"))),
        "referrals": [{"id": r.id, "referred_user_id": r.referred_user_id, "status": r.status,
                       "pending_bonus": str(r.pending_bonus), "paid_bonus": str(r.paid_bonus)} for r in rows],
    }

@app.get("/v1/team")
def team(user: User = Depends(current_user), dbs: Session = Depends(db)):
    rates = [10, 3, 2, 1, 1, 1, 1, 1, 1]
    frontier = {user.id}
    visited = {user.id}
    members = []
    for level, rate in enumerate(rates, start=1):
        if not frontier:
            break
        rows = dbs.execute(
            select(Referral, User)
            .join(User, User.id == Referral.referred_user_id)
            .where(Referral.referrer_user_id.in_(frontier))
            .order_by(Referral.created_at.asc(), Referral.id.asc())
        ).all()
        next_frontier = set()
        for referral, member in rows:
            if member.id in visited:
                continue
            visited.add(member.id)
            next_frontier.add(member.id)
            local, sep, domain = member.email.partition("@")
            members.append({
                "member_id": member.id,
                "email": (local[:1] + "***" + sep + domain) if sep else "Member",
                "status": member.status,
                "joined_at": member.created_at.isoformat() if member.created_at else None,
                "level": level,
                "level_rate_percent": rate
            })
        frontier = next_frontier
    return {
        "code": user.referral_code,
        "policy": [{"level": i + 1, "rate_percent": rate} for i, rate in enumerate(rates)],
        "policy_total_percent": sum(rates),
        "member_count": len(members),
        "active_levels": len({m["level"] for m in members}),
        "members": members
    }


@app.get("/v1/notifications")
def notifications(user: User = Depends(current_user), dbs: Session = Depends(db)):
    rows = dbs.scalars(select(Notification).where(Notification.user_id == user.id).order_by(Notification.id.desc()).limit(100)).all()
    return [{"id":n.id,"title":n.title,"body":n.body,"read":n.read,"created_at":n.created_at} for n in rows]

@app.post("/v1/notifications/{notification_id}/read")
def mark_notification_read(notification_id:int,user:User=Depends(current_user),dbs:Session=Depends(db),_:None=Depends(require_csrf)):
    n=dbs.scalar(select(Notification).where(Notification.id==notification_id,Notification.user_id==user.id))
    if not n: raise HTTPException(404,"Notification not found")
    n.read=True; dbs.commit(); return {"ok":True}

@app.get("/v1/kyc/status")
def kyc_status(user: User = Depends(current_user)):
    return {"status": user.kyc_status, "next_action": None if user.kyc_status == "verified" else "verification_required"}

@app.get("/v1/wallet")
def wallet(user: User = Depends(current_user), dbs: Session = Depends(db)):
    w = dbs.scalar(select(Wallet).where(Wallet.user_id==user.id))
    return {"available": str(w.available), "invested": str(w.invested), "pending": str(w.pending), "currency": "USDT"}


@app.get("/v1/transactions/summary")
def transactions_summary(user: User = Depends(current_user), dbs: Session = Depends(db)):
    rows = dbs.scalars(select(LedgerEntry).where(LedgerEntry.user_id==user.id).order_by(LedgerEntry.id.desc()).limit(100)).all()
    posted = [r for r in rows if r.status=="posted"]
    credits = sum((r.amount for r in posted if r.amount > 0), Decimal("0"))
    debits = sum((-r.amount for r in posted if r.amount < 0), Decimal("0"))
    return {"count":len(rows),"posted_credits":str(credits),"posted_debits":str(debits),"currency":"USDT"}
@app.get("/v1/transactions")
def transactions(user: User = Depends(current_user), dbs: Session = Depends(db)):
    rows = dbs.scalars(select(LedgerEntry).where(LedgerEntry.user_id==user.id).order_by(LedgerEntry.id.desc()).limit(100)).all()
    return [{"id":r.id,"kind":r.kind,"amount":str(r.amount),"currency":r.currency,"reference":r.reference,"status":r.status,"created_at":r.created_at} for r in rows]

@app.get("/v1/autoinvest/strategies")
def strategies():
    return {"strategies":[
        {"id":"core-crypto","name":"Core Crypto","type":"crypto","status":"available"},
        {"id":"global-fx","name":"Global FX","type":"fx","status":"available"}]}






def ledger_account_balances(dbs: Session, user_id: int) -> dict[str, Decimal]:
    rows = dbs.execute(
        select(LedgerPosting.account, func.coalesce(func.sum(LedgerPosting.debit), 0), func.coalesce(func.sum(LedgerPosting.credit), 0))
        .where(LedgerPosting.user_id == user_id)
        .group_by(LedgerPosting.account)
    ).all()
    return {account: Decimal(str(debits)) - Decimal(str(credits)) for account, debits, credits in rows}

@app.post("/v1/autoinvest")
def create_autoinvest(body: AutoInvestIn, user: User = Depends(current_user), dbs: Session = Depends(db),
                      _: None = Depends(require_csrf), idem: str = Depends(require_idempotency_key)):
    existing = dbs.scalar(select(IdempotencyKey).where(IdempotencyKey.user_id == user.id, IdempotencyKey.key == idem, IdempotencyKey.endpoint == "/v1/autoinvest"))
    if existing:
        import json
        return json.loads(existing.response_body)
    try:
        allowed_amounts = {Decimal("10"), Decimal("25"), Decimal("50"), Decimal("100"), Decimal("250"), Decimal("500"), Decimal("1000"), Decimal("2500"), Decimal("5000"), Decimal("10000"), Decimal("25000"), Decimal("50000") }
        if body.amount not in allowed_amounts:
            raise HTTPException(422, "Choose one of the available Auto-Invest amounts in Basic or Pro.")
        if user.kyc_status != "verified":
            raise HTTPException(403, "Identity verification is required before Auto-Invest activation.")
        try:
            from app.autoinvest_execution import execution_provider
            execution, execution_mode = execution_provider()
        except RuntimeError as exc:
            raise HTTPException(503, str(exc))
        if execution_mode == "disabled":
            raise HTTPException(503, "Auto-Invest execution provider is not configured. No funds have been reserved.")
        strategy_name = {"core-crypto":"Core Crypto","global-fx":"Global FX"}.get(body.strategy, body.strategy)
        w = dbs.scalar(select(Wallet).where(Wallet.user_id == user.id).with_for_update())
        if not w:
            raise HTTPException(404, "Wallet not found")
        active_principal = dbs.scalar(
            select(func.coalesce(func.sum(AutoInvest.amount), 0)).where(
                AutoInvest.user_id == user.id,
                AutoInvest.status.in_(["active", "paused"]),
            )
        ) or Decimal("0")
        if Decimal(str(active_principal)) + body.amount > Decimal("50000"):
            raise HTTPException(409, "The maximum active Auto-Invest principal per account is 50,000 USDT.")
        reference = "AI-" + secrets.token_hex(6).upper()
        transfer_wallet_balance(dbs, user_id=user.id, amount=body.amount,
                                source="user.available", destination="user.invested", reference=reference)
        w.available -= body.amount
        w.invested += body.amount
        strategy = AutoInvest(user_id=user.id, strategy=strategy_name, amount=body.amount,
                              duration_weeks=body.duration_weeks, status="active")
        dbs.add(strategy)
        dbs.add(LedgerEntry(user_id=user.id, kind="autoinvest_debit", amount=-body.amount,
                            reference=reference, status="posted"))
        dbs.flush()
        result = {"id": strategy.id, "strategy": strategy.strategy, "amount": str(strategy.amount),
                  "duration_weeks": strategy.duration_weeks, "status": strategy.status}
        import json
        dbs.add(IdempotencyKey(user_id=user.id, key=idem, endpoint="/v1/autoinvest",
                               response_status=201, response_body=json.dumps(result)))
        dbs.commit()
        return result
    except HTTPException:
        dbs.rollback()
        raise



@app.get("/v1/autoinvest/active")
def active_autoinvest(user: User = Depends(current_user), dbs: Session = Depends(db)):
    rows = dbs.scalars(select(AutoInvest).where(AutoInvest.user_id == user.id).order_by(AutoInvest.id.desc())).all()
    return [{"id":r.id,"strategy":r.strategy,"amount":str(r.amount),"duration_weeks":r.duration_weeks,"status":r.status,"created_at":r.created_at} for r in rows]

@app.post("/v1/autoinvest/{autoinvest_id}/pause")
def pause_autoinvest(autoinvest_id:int,user:User=Depends(current_user),dbs:Session=Depends(db),_:None=Depends(require_csrf)):
    row=dbs.scalar(select(AutoInvest).where(AutoInvest.id==autoinvest_id,AutoInvest.user_id==user.id))
    if not row: raise HTTPException(404,"Auto-Invest not found")
    if row.status != "active": raise HTTPException(409,"Only active strategies can be paused")
    row.status="paused"; dbs.add(Notification(user_id=user.id,title="Auto-Invest paused",body=f"{row.strategy} has been paused.")); dbs.commit()
    return {"id":row.id,"status":row.status}

@app.post("/v1/autoinvest/{autoinvest_id}/resume")
def resume_autoinvest(autoinvest_id:int,user:User=Depends(current_user),dbs:Session=Depends(db),_:None=Depends(require_csrf)):
    row=dbs.scalar(select(AutoInvest).where(AutoInvest.id==autoinvest_id,AutoInvest.user_id==user.id))
    if not row: raise HTTPException(404,"Auto-Invest not found")
    if row.status != "paused": raise HTTPException(409,"Only paused strategies can be resumed")
    row.status="active"; dbs.add(Notification(user_id=user.id,title="Auto-Invest resumed",body=f"{row.strategy} is active again.")); dbs.commit()
    return {"id":row.id,"status":row.status}

@app.post("/v1/autoinvest/{autoinvest_id}/release")
def release_autoinvest(autoinvest_id:int,user:User=Depends(current_user),dbs:Session=Depends(db),_:None=Depends(require_csrf),idem:str=Depends(require_idempotency_key)):
    existing=dbs.scalar(select(IdempotencyKey).where(IdempotencyKey.user_id==user.id,IdempotencyKey.key==idem,IdempotencyKey.endpoint==f"/v1/autoinvest/{autoinvest_id}/release"))
    if existing: return json.loads(existing.response_body)
    row=dbs.scalar(select(AutoInvest).where(AutoInvest.id==autoinvest_id,AutoInvest.user_id==user.id).with_for_update())
    if not row: raise HTTPException(404,"Auto-Invest not found")
    if row.status not in ("active","paused"): raise HTTPException(409,"Strategy cannot be released")
    raise HTTPException(409, "Auto-Invest principal is locked. Only separately verified, withdrawable returns may be requested.")
    reference="AIR-"+secrets.token_hex(6).upper()
    transfer_wallet_balance(dbs,user_id=user.id,amount=row.amount,source="user.invested",destination="user.available",reference=reference)
    w=dbs.scalar(select(Wallet).where(Wallet.user_id==user.id).with_for_update()); w.invested-=row.amount; w.available+=row.amount
    row.status="released"
    dbs.add(LedgerEntry(user_id=user.id,kind="autoinvest_release",amount=row.amount,reference=reference,status="posted"))
    dbs.add(Notification(user_id=user.id,title="Funds released",body=f"{row.strategy} principal returned to your available balance."))
    result={"id":row.id,"status":row.status,"released_amount":str(row.amount)}
    dbs.add(IdempotencyKey(user_id=user.id,key=idem,endpoint=f"/v1/autoinvest/{autoinvest_id}/release",response_status=200,response_body=json.dumps(result)))
    dbs.commit(); return result

@app.get("/v1/portfolio")
def portfolio(user: User = Depends(current_user), dbs: Session = Depends(db)):
    w = dbs.scalar(select(Wallet).where(Wallet.user_id == user.id))
    count = dbs.scalar(select(func.count(AutoInvest.id)).where(AutoInvest.user_id == user.id, AutoInvest.status == "active")) or 0
    return {"currency":"USDT","available":str(w.available),"invested":str(w.invested),
            "total":str(w.available + w.invested),"active":str(count),"strategy_count":int(count)}

@app.get("/v1/ledger/integrity")
def ledger_integrity(user: User = Depends(current_user), dbs: Session = Depends(db)):
    tx_ids = dbs.scalars(select(LedgerTransaction.id)).all()
    checked = 0
    unbalanced = []
    for tx_id in tx_ids:
        debits = dbs.scalar(select(func.coalesce(func.sum(LedgerPosting.debit), 0)).where(LedgerPosting.transaction_id == tx_id))
        credits = dbs.scalar(select(func.coalesce(func.sum(LedgerPosting.credit), 0)).where(LedgerPosting.transaction_id == tx_id))
        checked += 1
        if Decimal(str(debits)) != Decimal(str(credits)):
            unbalanced.append(tx_id)
    w = dbs.scalar(select(Wallet).where(Wallet.user_id == user.id))
    balances = ledger_account_balances(dbs, user.id)
    wallet_available = w.available if w else Decimal("0")
    wallet_invested = w.invested if w else Decimal("0")
    wallet_pending = w.pending if w else Decimal("0")
    expected_available = balances.get("user.available", Decimal("0"))
    expected_invested = balances.get("user.invested", Decimal("0"))
    expected_pending = balances.get("user.pending", Decimal("0"))
    wallet_mismatches = {
        "available": str((wallet_available - expected_available).normalize()),
        "invested": str((wallet_invested - expected_invested).normalize()),
        "pending": str((wallet_pending - expected_pending).normalize()),
    }
    wallet_balanced = all(Decimal(v) == Decimal("0") for v in wallet_mismatches.values())
    return {"currency":"USDT","checked_transactions":checked,"balanced":not unbalanced,
            "unbalanced_transaction_ids":unbalanced[:20],"wallet_balanced":wallet_balanced,
            "wallet_mismatches":wallet_mismatches}

@app.get("/v1/portfolio/valuation-status")
def valuation_status(user: User = Depends(current_user), dbs: Session = Depends(db)):
    sources = dbs.scalars(select(ValuationSource).order_by(ValuationSource.strategy.asc())).all()
    return {"sources":[{"strategy":s.strategy,"provider":s.provider,"enabled":s.enabled,"last_sync_at":s.last_sync_at,"last_error":s.last_error} for s in sources]}

@app.get("/v1/portfolio/performance")
def portfolio_performance(user: User = Depends(current_user), dbs: Session = Depends(db)):
    w = dbs.scalar(select(Wallet).where(Wallet.user_id == user.id))
    rows = dbs.scalars(select(LedgerEntry).where(LedgerEntry.user_id == user.id).order_by(LedgerEntry.id.asc()).limit(500)).all()
    deposits = sum((r.amount for r in rows if r.kind == "deposit" and r.status == "posted"), Decimal("0"))
    releases = sum((r.amount for r in rows if r.kind == "autoinvest_release" and r.status == "posted"), Decimal("0"))
    invested_debits = sum((-r.amount for r in rows if r.kind == "autoinvest_debit" and r.status == "posted"), Decimal("0"))
    net_contributed = deposits + releases
    current_total = (w.available + w.invested) if w else Decimal("0")
    realized = current_total - net_contributed
    return {
        "currency":"USDT",
        "available":str(w.available if w else Decimal("0")),
        "invested":str(w.invested if w else Decimal("0")),
        "total":str(current_total),
        "net_contributed":str(net_contributed),
        "realized_unpriced_change":str(realized),
        "valuation_status":"unpriced",
        "ledger_autoinvest_debits":str(invested_debits),
        "note":"Performance is unpriced until a real strategy valuation feed is connected. No return is inferred from wallet balances."
    }



from app.funding_routes import router as funding_router
app.include_router(funding_router)


class ValuationIn(BaseModel):
    value: Decimal = Field(ge=0)
    source: str = Field(min_length=1, max_length=80)
    as_of: datetime

@app.get("/v1/profile")
def profile(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "status": user.status, "kyc_status": user.kyc_status, "referral_code": user.referral_code}

@app.get("/v1/admin/blockchain/status")
def admin_blockchain_status(x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key")):
    expected = os.getenv("ASTER_ADMIN_API_KEY", "")
    if len(expected) < 32 or not x_aster_admin_key or not hmac.compare_digest(expected, x_aster_admin_key):
        raise HTTPException(403, "Admin authorization required")
    tron_enabled = os.getenv("ASTER_TRON_ENABLED", "false").strip().lower() == "true"
    return {
        "ok": True,
        "bep20": {
            "configured": bool(os.getenv("ASTER_BSC_RPC_URL")),
            "confirmations": max(1, int(os.getenv("ASTER_BSC_CONFIRMATIONS", "12"))),
        },
        "trc20": {
            "enabled": tron_enabled,
            "configured": tron_enabled,
            "api_key_configured": bool(os.getenv("ASTER_TRON_API_KEY")),
            "confirmations": max(1, int(os.getenv("ASTER_TRON_CONFIRMATIONS", "1"))),
        },
    }

@app.post("/v1/admin/blockchain/scan")
def admin_blockchain_scan(x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"), dbs: Session = Depends(db)):
    expected = os.getenv("ASTER_ADMIN_API_KEY", "")
    if len(expected) < 32 or not x_aster_admin_key or not hmac.compare_digest(expected, x_aster_admin_key):
        raise HTTPException(403, "Admin authorization required")
    try:
        from app.blockchain import scan_once
        return {"ok": True, "result": scan_once(dbs)}
    except Exception as exc:
        dbs.rollback()
        raise HTTPException(502, f"Blockchain scan failed: {type(exc).__name__}")

@app.get("/v1/autoinvest/{autoinvest_id}/valuation")
def get_strategy_valuation(autoinvest_id: int, user: User = Depends(current_user), dbs: Session = Depends(db)):
    row = dbs.scalar(select(AutoInvest).where(AutoInvest.id == autoinvest_id, AutoInvest.user_id == user.id))
    if not row:
        raise HTTPException(404, "Auto-Invest not found")
    valuation = dbs.scalar(select(StrategyValuation).where(StrategyValuation.autoinvest_id == row.id).order_by(StrategyValuation.as_of.desc()))
    if not valuation:
        return {"autoinvest_id": row.id, "status": "unpriced"}
    return {"autoinvest_id": row.id, "value": str(valuation.value), "source": valuation.source, "as_of": valuation.as_of, "status": "priced"}

@app.post("/v1/autoinvest/{autoinvest_id}/valuation")
def set_strategy_valuation(
    autoinvest_id: int,
    body: ValuationIn,
    x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"),
    dbs: Session = Depends(db),
):
    # Valuations are trusted financial records, never member-editable data.
    # Until a reviewed valuation provider is deployed, only the tightly
    # controlled admin service may submit a timestamped valuation.
    _require_admin(x_aster_admin_key)
    row = dbs.scalar(select(AutoInvest).where(AutoInvest.id == autoinvest_id))
    if not row:
        raise HTTPException(404, "Auto-Invest not found")
    validate_valuation(body.value, body.as_of)
    valuation = StrategyValuation(autoinvest_id=row.id, value=body.value, source=body.source, as_of=utc_datetime(body.as_of))
    dbs.add(valuation)
    dbs.commit()
    return {"autoinvest_id": row.id, "value": str(valuation.value), "source": valuation.source, "as_of": valuation.as_of, "status": "priced"}

@app.post("/v1/autoinvest/{autoinvest_id}/cancel")
def cancel_autoinvest(autoinvest_id: int, user: User = Depends(current_user), dbs: Session = Depends(db), _: None = Depends(require_csrf)):
    row = dbs.scalar(select(AutoInvest).where(AutoInvest.id == autoinvest_id, AutoInvest.user_id == user.id).with_for_update())
    if not row:
        raise HTTPException(404, "Auto-Invest not found")
    if row.status not in {"active", "paused"}:
        raise HTTPException(409, "Strategy cannot be cancelled")
    raise HTTPException(409, "Auto-Invest principal is locked and cannot be cancelled or released.")
    reference = "AIC-" + secrets.token_hex(6).upper()
    transfer_wallet_balance(dbs, user_id=user.id, amount=row.amount, source="user.invested", destination="user.available", reference=reference)
    wallet_row = dbs.scalar(select(Wallet).where(Wallet.user_id == user.id).with_for_update())
    wallet_row.invested -= row.amount
    wallet_row.available += row.amount
    row.status = "cancelled"
    dbs.add(LedgerEntry(user_id=user.id, kind="autoinvest_cancel", amount=row.amount, reference=reference, status="posted"))
    dbs.add(Notification(user_id=user.id, title="Auto-Invest cancelled", body=f"{row.strategy} has been cancelled."))
    dbs.commit()
    return {"id": row.id, "status": row.status, "released_amount": str(row.amount)}

@app.post("/v1/admin/autoinvest/sync")
def admin_autoinvest_sync_v31(limit: int = 100, x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"), dbs: Session = Depends(db)):
    expected = os.getenv("ASTER_ADMIN_API_KEY", "")
    if len(expected) < 32 or not x_aster_admin_key or not hmac.compare_digest(expected, x_aster_admin_key):
        raise HTTPException(403, "Admin authorization required")
    if limit < 1 or limit > 500:
        raise HTTPException(422, "limit must be between 1 and 500")
    from app.autoinvest_engine import sync_status
    result = sync_status(dbs, limit=limit)
    if not result["ok"]:
        raise HTTPException(503, result["error"])
    return result

@app.post("/v1/admin/autoinvest/execute")
def admin_autoinvest_execute_v31(limit: int = 25, x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"), dbs: Session = Depends(db)):
    expected = os.getenv("ASTER_ADMIN_API_KEY", "")
    if len(expected) < 32 or not x_aster_admin_key or not hmac.compare_digest(expected, x_aster_admin_key):
        raise HTTPException(403, "Admin authorization required")
    if limit < 1 or limit > 100:
        raise HTTPException(422, "limit must be between 1 and 100")
    try:
        from app.autoinvest_execution import execution_provider
        provider, mode = execution_provider()
        if mode == "disabled":
            raise RuntimeError("Auto-Invest execution provider is not configured")
        positions = dbs.scalars(select(AutoInvest).where(AutoInvest.status == "active").order_by(AutoInvest.id.asc()).limit(limit)).all()
        results = [{"autoinvest_id": p.id, "provider_reference": provider.execute(p).provider_reference} for p in positions]
        return {"ok": True, "mode": mode, "count": len(results), "items": results}
    except RuntimeError as exc:
        dbs.rollback()
        raise HTTPException(503, str(exc))



@app.get("/v1/admin/withdrawals/queue")
def admin_withdrawal_queue(
    limit: int = 100,
    x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"),
    dbs: Session = Depends(db),
):
    expected = os.getenv("ASTER_ADMIN_API_KEY", "")
    if len(expected) < 32 or not x_aster_admin_key or not hmac.compare_digest(expected, x_aster_admin_key):
        raise HTTPException(403, "Admin authorization required")
    if limit < 1 or limit > 500:
        raise HTTPException(422, "limit must be between 1 and 500")
    rows = dbs.scalars(select(WithdrawalRequest).where(
        WithdrawalRequest.status.in_(["pending", "approved"])
    ).order_by(WithdrawalRequest.created_at.asc()).limit(limit)).all()
    return {"items": [{
        "id": r.id, "user_id": r.user_id, "amount": str(r.amount),
        "currency": r.currency, "network": r.network, "address": r.address,
        "status": r.status, "provider_reference": r.provider_reference,
        "created_at": r.created_at.isoformat(),
    } for r in rows]}


@app.post("/v1/admin/withdrawals/{withdrawal_id}/approve")
def admin_approve_withdrawal(
    withdrawal_id: int,
    x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"),
    dbs: Session = Depends(db),
):
    expected = os.getenv("ASTER_ADMIN_API_KEY", "")
    if len(expected) < 32 or not x_aster_admin_key or not hmac.compare_digest(expected, x_aster_admin_key):
        raise HTTPException(403, "Admin authorization required")
    row = dbs.scalar(select(WithdrawalRequest).where(
        WithdrawalRequest.id == withdrawal_id
    ).with_for_update())
    if not row:
        raise HTTPException(404, "Withdrawal not found")
    if row.status != "pending":
        raise HTTPException(409, f"Cannot approve withdrawal in {row.status} status")
    if row.network != "BEP20":
        raise HTTPException(422, "Only USDT-BEP20 withdrawals can be approved. Reject legacy requests on other networks to release their reserved balances.")
    owner = dbs.scalar(select(User).where(User.id == row.user_id))
    if not owner or owner.kyc_status != "verified":
        raise HTTPException(403, "Identity verification is required before withdrawal approval")
    row.status = "approved"
    dbs.add(AuditEvent(user_id=row.user_id, event_type="withdrawal_approved",
        metadata_json=json.dumps({"withdrawal_id": row.id, "amount": str(row.amount)})))
    dbs.add(Notification(user_id=row.user_id, title="Withdrawal approved",
        body="Your withdrawal request has been approved and is awaiting secure provider processing."))
    dbs.commit()
    return {"id": row.id, "status": row.status}


@app.post("/v1/admin/withdrawals/{withdrawal_id}/reject")
def admin_reject_withdrawal(
    withdrawal_id: int,
    reason: str = "Rejected after review",
    x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"),
    dbs: Session = Depends(db),
):
    expected = os.getenv("ASTER_ADMIN_API_KEY", "")
    if len(expected) < 32 or not x_aster_admin_key or not hmac.compare_digest(expected, x_aster_admin_key):
        raise HTTPException(403, "Admin authorization required")
    row = dbs.scalar(select(WithdrawalRequest).where(
        WithdrawalRequest.id == withdrawal_id
    ).with_for_update())
    if not row:
        raise HTTPException(404, "Withdrawal not found")
    if row.status != "pending":
        raise HTTPException(409, f"Cannot reject withdrawal in {row.status} status")
    from app.withdrawal_engine import reconcile_withdrawal_failure
    try:
        result = reconcile_withdrawal_failure(
            dbs, provider_reference=row.provider_reference,
            reason="admin_rejected",
        )
    except ValueError as exc:
        dbs.rollback()
        raise HTTPException(409, str(exc))
    dbs.add(Notification(user_id=row.user_id, title="Withdrawal rejected",
        body="Your withdrawal request was rejected and the reserved amount was returned to your available balance."))
    dbs.add(AuditEvent(user_id=row.user_id, event_type="withdrawal_admin_rejected",
        metadata_json=json.dumps({"withdrawal_id": row.id, "reason": reason[:300]})))
    dbs.commit()
    return {"id": row.id, "status": result["status"], "released_amount": str(row.amount)}

@app.post("/v1/admin/withdrawals/process")
def admin_process_withdrawals_v32(
    limit: int = 25,
    x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"),
    dbs: Session = Depends(db),
):
    expected = os.getenv("ASTER_ADMIN_API_KEY", "")
    if len(expected) < 32 or not x_aster_admin_key or not hmac.compare_digest(expected, x_aster_admin_key):
        raise HTTPException(403, "Admin authorization required")
    if limit < 1 or limit > 100:
        raise HTTPException(422, "limit must be between 1 and 100")
    try:
        from app.provider_adapters import ProviderConfigurationError, withdrawal_provider
        from app.withdrawal_engine import process_pending_withdrawals
        provider, mode = withdrawal_provider()
        result = process_pending_withdrawals(dbs, provider, limit=limit)
        return {"ok": True, "mode": mode, "items": result}
    except ProviderConfigurationError as exc:
        dbs.rollback()
        raise HTTPException(503, str(exc))
    except RuntimeError as exc:
        dbs.rollback()
        raise HTTPException(502, str(exc))


def _require_admin(x_aster_admin_key: Optional[str]) -> None:
    expected = os.getenv("ASTER_ADMIN_API_KEY", "")
    if len(expected) < 32 or not x_aster_admin_key or not hmac.compare_digest(expected, x_aster_admin_key):
        raise HTTPException(403, "Admin authorization required")


@app.get("/v1/admin/operations/summary")
def admin_operations_summary(
    x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"),
    dbs: Session = Depends(db),
):
    _require_admin(x_aster_admin_key)
    from app.funding import BlockchainTransfer

    def counts(model):
        rows = dbs.execute(
            select(model.status, func.count(model.id)).group_by(model.status)
        ).all()
        return {str(status): int(total) for status, total in rows}

    pending_referrals = dbs.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount), 0)).where(
            LedgerEntry.kind == "referral_bonus",
            LedgerEntry.status == "pending",
        )
    ) or Decimal("0")
    return {
        "deposits": counts(DepositIntent),
        "withdrawals": counts(WithdrawalRequest),
        "blockchain_transfers": counts(BlockchainTransfer),
        "pending_referral_liability": str(pending_referrals),
        "referral_settlement_enabled": False,
        "note": "Referral rewards remain pending liabilities until a separately approved settlement reserve and policy are configured.",
    }


@app.get("/v1/admin/blockchain/quarantine")
def admin_blockchain_quarantine(
    limit: int = 100,
    x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"),
    dbs: Session = Depends(db),
):
    _require_admin(x_aster_admin_key)
    from app.funding import BlockchainTransfer
    if limit < 1 or limit > 500:
        raise HTTPException(422, "limit must be between 1 and 500")
    rows = dbs.scalars(
        select(BlockchainTransfer)
        .where(BlockchainTransfer.status.in_(["quarantined", "reconciliation_required", "review_required"]))
        .order_by(BlockchainTransfer.observed_at.asc())
        .limit(limit)
    ).all()
    return {
        "items": [{
            "id": row.id,
            "network": row.network,
            "tx_hash": row.tx_hash,
            "amount": str(row.amount),
            "token_contract": row.token_contract,
            "from_address": row.from_address,
            "to_address": row.to_address,
            "status": row.status,
            "deposit_intent_id": row.deposit_intent_id,
            "observed_at": row.observed_at.isoformat(),
        } for row in rows]
    }


@app.get("/v1/admin/referrals/pending")
def admin_pending_referral_rewards(
    limit: int = 100,
    x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"),
    dbs: Session = Depends(db),
):
    _require_admin(x_aster_admin_key)
    if limit < 1 or limit > 500:
        raise HTTPException(422, "limit must be between 1 and 500")
    rows = dbs.scalars(
        select(LedgerEntry)
        .where(LedgerEntry.kind == "referral_bonus", LedgerEntry.status == "pending")
        .order_by(LedgerEntry.created_at.asc())
        .limit(limit)
    ).all()
    return {"items": [{
        "id": row.id,
        "user_id": row.user_id,
        "amount": str(row.amount),
        "currency": row.currency,
        "reference": row.reference,
        "status": row.status,
        "created_at": row.created_at.isoformat(),
    } for row in rows]}


class DepositAttributionApprovalIn(BaseModel):
    deposit_intent_id: int = Field(gt=0)
    review_reference: str = Field(min_length=6, max_length=160)


@app.post("/v1/admin/blockchain/transfers/{transfer_id}/approve-attribution")
def admin_approve_deposit_attribution(
    transfer_id: int,
    body: DepositAttributionApprovalIn,
    x_aster_admin_key: Optional[str] = Header(default=None, alias="X-Aster-Admin-Key"),
    dbs: Session = Depends(db),
):
    _require_admin(x_aster_admin_key)
    from app.blockchain import credit_transfer, bsc_config, tron_config
    from app.funding import BlockchainTransfer
    from app.treasury import BEP20, TRC20, treasury_address

    transfer = dbs.scalar(
        select(BlockchainTransfer)
        .where(BlockchainTransfer.id == transfer_id)
        .with_for_update()
    )
    if not transfer:
        raise HTTPException(404, "Blockchain transfer not found")

    intent = dbs.scalar(
        select(DepositIntent)
        .where(DepositIntent.id == body.deposit_intent_id)
        .with_for_update()
    )
    if not intent:
        raise HTTPException(404, "Deposit intent not found")

    if transfer.status == "credited" and transfer.deposit_intent_id == intent.id:
        return {"id": transfer.id, "status": "credited", "duplicate": True}
    owner = dbs.scalar(select(User).where(User.id == intent.user_id))
    if not owner or owner.kyc_status != "verified":
        raise HTTPException(403, "Identity verification is required before deposit attribution can be approved")
    if intent.status not in {"pending", "transaction_submitted", "review_required"}:
        raise HTTPException(409, f"Deposit intent cannot be approved from {intent.status}")
    if transfer.status not in {"quarantined", "confirmed", "review_required"}:
        raise HTTPException(409, f"Transfer cannot be approved from {transfer.status}")

    tx_hash = transfer.tx_hash.split(":", 1)[0].lower()
    if intent.network == BEP20:
        expected_contract = bsc_config()["usdt"].lower()
        recipient_matches = transfer.to_address.lower() == treasury_address(BEP20).lower()
    elif intent.network == TRC20:
        expected_contract = tron_config()["usdt"].lower()
        recipient_matches = transfer.to_address == treasury_address(TRC20)
    else:
        raise HTTPException(422, "Unsupported deposit network")

    if (
        transfer.network != intent.network
        or intent.currency != "USDT"
        or intent.tx_hash != tx_hash
        or intent.deposit_address != treasury_address(intent.network)
        or not recipient_matches
        or transfer.token_contract.lower() != expected_contract
    ):
        raise HTTPException(409, "Transfer does not match the selected deposit intent, token contract or recipient")

    if intent.amount is not None and intent.amount != transfer.amount:
        raise HTTPException(409, "Deposit amount mismatch")

    matching_events = dbs.scalar(
        select(func.count(BlockchainTransfer.id)).where(
            BlockchainTransfer.network == transfer.network,
            or_(
                BlockchainTransfer.tx_hash.like(tx_hash + ":%"),
                BlockchainTransfer.tx_hash == tx_hash,
            ),
        )
    ) or 0
    if int(matching_events) != 1:
        raise HTTPException(409, "Transaction contains multiple treasury transfers and cannot be auto-attributed")

    transfer.status = "confirmed"
    if not credit_transfer(dbs, transfer, attribution_verified=True):
        dbs.rollback()
        raise HTTPException(409, "Deposit attribution could not be reconciled")

    dbs.add(AuditEvent(
        user_id=intent.user_id,
        event_type="deposit_attribution_admin_approved",
        metadata_json=json.dumps({
            "transfer_id": transfer.id,
            "deposit_intent_id": intent.id,
            "review_reference": body.review_reference,
            "network": transfer.network,
            "tx_hash": transfer.tx_hash,
            "amount": str(transfer.amount),
        }),
    ))
    dbs.commit()
    return {
        "id": transfer.id,
        "deposit_intent_id": intent.id,
        "status": transfer.status,
        "amount": str(transfer.amount),
        "review_reference": body.review_reference,
        "duplicate": False,
    }
