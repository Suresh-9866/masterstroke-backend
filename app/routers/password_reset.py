"""Subscriber "Forgot password" with mobile OTP, plus the admin acknowledgement list.

Flow (all public, no login needed):
  1. POST /portal/auth/forgot-password/request  {phone}           -> OTP sent to the mobile
  2. POST /portal/auth/forgot-password/verify   {phone, otp}      -> short-lived reset token
  3. POST /portal/auth/forgot-password/reset    {phone, reset_token, new_password}

Every completed reset is listed for the admin, who acknowledges it:
  GET  /admin/password-resets
  POST /admin/password-resets/{id}/acknowledge
  POST /admin/password-resets/acknowledge-all
"""
import hashlib
import os
import secrets
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import and_, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_async_session
from ..models.password_reset import PortalPasswordReset
from ..models.portal import PortalNotification
from ..models.subscriber import Subscriber
from ..services import sms
from .portal import hash_password, verify_password

router = APIRouter(tags=["password-reset"])

OTP_TTL_MINUTES = 10
RESET_TOKEN_TTL_MINUTES = 15
MAX_OTP_ATTEMPTS = 5
RESEND_COOLDOWN_SECONDS = 30
MAX_REQUESTS_PER_HOUR = 5
MIN_PASSWORD_LENGTH = 6


def _clean_phone(phone: str) -> str:
    return "".join(filter(str.isdigit, phone or ""))[-10:]


def _mask(phone: str) -> str:
    return f"+91 ******{phone[-4:]}" if len(phone) >= 4 else phone


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def _client_ip(request: Request) -> Optional[str]:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else None


async def _find_subscriber(db: AsyncSession, phone: str) -> Optional[Subscriber]:
    res = await db.execute(
        select(Subscriber).where(
            and_(
                Subscriber.is_deleted == False,  # noqa: E712
                or_(
                    Subscriber.phone.like(f"%{phone}%"),
                    Subscriber.whatsapp_number.like(f"%{phone}%"),
                ),
            )
        )
    )
    return res.scalars().first()


async def _latest_request(db: AsyncSession, phone: str) -> Optional[PortalPasswordReset]:
    res = await db.execute(
        select(PortalPasswordReset)
        .where(PortalPasswordReset.phone == phone, PortalPasswordReset.user_type == "subscriber")
        .order_by(desc(PortalPasswordReset.id))
        .limit(1)
    )
    return res.scalars().first()


# ----------------------------------------------------------------------------
# Member side
# ----------------------------------------------------------------------------

class ForgotRequestIn(BaseModel):
    phone: str
    user_type: str = "subscriber"


class ForgotVerifyIn(BaseModel):
    phone: str
    otp: str
    user_type: str = "subscriber"


class ForgotResetIn(BaseModel):
    phone: str
    reset_token: str
    new_password: str
    user_type: str = "subscriber"


def _only_subscribers(user_type: str):
    if (user_type or "subscriber").lower() != "subscriber":
        raise HTTPException(status_code=400, detail="Password reset by OTP is available for subscribers only.")


@router.post("/portal/auth/forgot-password/request")
async def forgot_password_request(
    data: ForgotRequestIn, request: Request, db: AsyncSession = Depends(get_async_session)
):
    _only_subscribers(data.user_type)
    phone = _clean_phone(data.phone)
    if len(phone) != 10:
        raise HTTPException(status_code=400, detail="Please enter a valid 10-digit mobile number.")

    user = await _find_subscriber(db, phone)
    if not user:
        raise HTTPException(
            status_code=404,
            detail="This mobile number is not registered as a WINGS subscriber. Please check the number or contact your WINGS Admin.",
        )

    now = datetime.utcnow()
    last = await _latest_request(db, phone)
    if last and last.created_at and (now - last.created_at).total_seconds() < RESEND_COOLDOWN_SECONDS:
        wait = RESEND_COOLDOWN_SECONDS - int((now - last.created_at).total_seconds())
        raise HTTPException(status_code=429, detail=f"Please wait {wait} seconds before requesting another OTP.")

    recent = (await db.execute(
        select(func.count(PortalPasswordReset.id)).where(
            PortalPasswordReset.phone == phone,
            PortalPasswordReset.created_at >= now - timedelta(hours=1),
        )
    )).scalar() or 0
    if recent >= MAX_REQUESTS_PER_HOUR:
        raise HTTPException(status_code=429, detail="Too many OTP requests. Please try again after an hour.")

    # Close any open requests for this number: only the newest OTP is valid.
    await db.execute(
        update(PortalPasswordReset)
        .where(
            PortalPasswordReset.phone == phone,
            PortalPasswordReset.status.in_(["OTP Sent", "Verified"]),
        )
        .values(status="Expired")
    )

    otp = f"{secrets.randbelow(1_000_000):06d}"
    delivered, channel = sms.send_otp(user.whatsapp_number or user.phone or phone, otp, OTP_TTL_MINUTES)
    if not delivered:
        await db.commit()
        raise HTTPException(status_code=503, detail="We could not send the OTP right now. Please try again in a few minutes.")

    row = PortalPasswordReset(
        user_type="subscriber",
        user_id=user.id,
        member_name=user.owner_name,
        business_name=user.business_name,
        phone=phone,
        otp_hash=hash_password(otp),
        otp_expires_at=now + timedelta(minutes=OTP_TTL_MINUTES),
        otp_attempts=0,
        otp_channel=channel,
        status="OTP Sent",
        request_ip=_client_ip(request),
        created_at=now,
    )
    db.add(row)
    await db.commit()

    body = {
        "status": "success",
        "message": f"OTP sent to {_mask(phone)}. It is valid for {OTP_TTL_MINUTES} minutes.",
        "maskedPhone": _mask(phone),
        "expiresInSeconds": OTP_TTL_MINUTES * 60,
        "resendInSeconds": RESEND_COOLDOWN_SECONDS,
    }
    # Only for local testing: show the code on screen when no real SMS provider is set up.
    if channel == "console" and os.getenv("DEBUG_RETURN_OTP", "false").lower() in ("1", "true", "yes"):
        body["devOtp"] = otp
    return body


@router.post("/portal/auth/forgot-password/verify")
async def forgot_password_verify(data: ForgotVerifyIn, db: AsyncSession = Depends(get_async_session)):
    _only_subscribers(data.user_type)
    phone = _clean_phone(data.phone)
    otp = "".join(filter(str.isdigit, data.otp or ""))
    if len(otp) != 6:
        raise HTTPException(status_code=400, detail="Please enter the 6-digit OTP.")

    row = await _latest_request(db, phone)
    if not row or row.status != "OTP Sent":
        raise HTTPException(status_code=400, detail="No active OTP for this number. Please request a new OTP.")
    now = datetime.utcnow()
    if row.otp_expires_at < now:
        row.status = "Expired"
        await db.commit()
        raise HTTPException(status_code=400, detail="This OTP has expired. Please request a new OTP.")
    if (row.otp_attempts or 0) >= MAX_OTP_ATTEMPTS:
        row.status = "Blocked"
        await db.commit()
        raise HTTPException(status_code=429, detail="Too many wrong attempts. Please request a new OTP.")

    if not verify_password(otp, row.otp_hash):
        row.otp_attempts = (row.otp_attempts or 0) + 1
        left = MAX_OTP_ATTEMPTS - row.otp_attempts
        if left <= 0:
            row.status = "Blocked"
        await db.commit()
        if left <= 0:
            raise HTTPException(status_code=429, detail="Too many wrong attempts. Please request a new OTP.")
        raise HTTPException(
            status_code=400,
            detail=f"Incorrect OTP. {left} attempt{'s' if left != 1 else ''} left.",
        )

    token = secrets.token_urlsafe(32)
    row.status = "Verified"
    row.verified_at = now
    row.reset_token_hash = _sha256(token)
    row.reset_token_expires_at = now + timedelta(minutes=RESET_TOKEN_TTL_MINUTES)
    await db.commit()
    return {
        "status": "success",
        "message": "Mobile number verified. Please set your new password.",
        "resetToken": token,
        "memberName": row.member_name,
        "businessName": row.business_name,
    }


@router.post("/portal/auth/forgot-password/reset")
async def forgot_password_reset(data: ForgotResetIn, db: AsyncSession = Depends(get_async_session)):
    _only_subscribers(data.user_type)
    phone = _clean_phone(data.phone)
    new_password = data.new_password or ""
    if len(new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400, detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.")

    row = await _latest_request(db, phone)
    now = datetime.utcnow()
    if (
        not row
        or row.status != "Verified"
        or not row.reset_token_hash
        or not secrets.compare_digest(row.reset_token_hash, _sha256(data.reset_token or ""))
    ):
        raise HTTPException(status_code=400, detail="Your verification is no longer valid. Please start again.")
    if row.reset_token_expires_at and row.reset_token_expires_at < now:
        row.status = "Expired"
        await db.commit()
        raise HTTPException(status_code=400, detail="Your verification has expired. Please start again.")

    user = await db.get(Subscriber, row.user_id)
    if not user or user.is_deleted:
        raise HTTPException(status_code=404, detail="Subscriber account not found.")

    user.password_hash = hash_password(new_password)
    user.is_password_set = True
    row.status = "Completed"
    row.password_changed_at = now
    row.reset_token_hash = None
    row.acknowledged = False

    db.add(PortalNotification(
        user_type="subscriber",
        user_id=user.id,
        title="Password changed",
        message="Your WINGS portal password was reset using mobile OTP verification. "
                "If this was not you, contact your WINGS Admin immediately.",
        category="system",
    ))
    await db.commit()

    return {
        "status": "success",
        "message": "Your password has been reset. Please sign in with your new password.",
    }


# ----------------------------------------------------------------------------
# Admin side
# ----------------------------------------------------------------------------

def _admin_item(r: PortalPasswordReset) -> dict:
    return {
        "id": r.id,
        "userType": r.user_type,
        "userId": r.user_id,
        "memberName": r.member_name,
        "businessName": r.business_name,
        "phone": r.phone,
        "channel": r.otp_channel,
        "requestedAt": _iso(r.created_at),
        "passwordChangedAt": _iso(r.password_changed_at),
        "acknowledged": bool(r.acknowledged),
        "acknowledgedBy": r.acknowledged_by,
        "acknowledgedAt": _iso(r.acknowledged_at),
    }


class AcknowledgeIn(BaseModel):
    acknowledged_by: Optional[str] = None


@router.get("/admin/password-resets")
async def list_password_resets(
    status: str = Query("all", pattern="^(all|pending|acknowledged)$"),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_async_session),
):
    base = PortalPasswordReset.status == "Completed"
    stmt = select(PortalPasswordReset).where(base)
    if status == "pending":
        stmt = stmt.where(PortalPasswordReset.acknowledged == False)  # noqa: E712
    elif status == "acknowledged":
        stmt = stmt.where(PortalPasswordReset.acknowledged == True)  # noqa: E712
    rows = (await db.execute(stmt.order_by(desc(PortalPasswordReset.password_changed_at)).limit(limit))).scalars().all()
    pending = (await db.execute(
        select(func.count(PortalPasswordReset.id)).where(base, PortalPasswordReset.acknowledged == False)  # noqa: E712
    )).scalar() or 0
    return {"items": [_admin_item(r) for r in rows], "pendingCount": pending}


@router.post("/admin/password-resets/acknowledge-all")
async def acknowledge_all_password_resets(data: AcknowledgeIn, db: AsyncSession = Depends(get_async_session)):
    now = datetime.utcnow()
    result = await db.execute(
        update(PortalPasswordReset)
        .where(PortalPasswordReset.status == "Completed", PortalPasswordReset.acknowledged == False)  # noqa: E712
        .values(acknowledged=True, acknowledged_by=(data.acknowledged_by or "Admin")[:120], acknowledged_at=now)
    )
    await db.commit()
    return {"status": "success", "acknowledged": result.rowcount or 0}


@router.post("/admin/password-resets/{reset_id}/acknowledge")
async def acknowledge_password_reset(
    reset_id: int, data: AcknowledgeIn, db: AsyncSession = Depends(get_async_session)
):
    row = await db.get(PortalPasswordReset, reset_id)
    if not row or row.status != "Completed":
        raise HTTPException(status_code=404, detail="Password change record not found.")
    if not row.acknowledged:
        row.acknowledged = True
        row.acknowledged_by = (data.acknowledged_by or "Admin")[:120]
        row.acknowledged_at = datetime.utcnow()
        await db.commit()
    return {"status": "success", "item": _admin_item(row)}
