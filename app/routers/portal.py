import json
import random
import time
import hashlib
import secrets
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status, Query
from pydantic import BaseModel
from sqlalchemy import select, and_, or_, func, desc, false
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_async_session
from ..models.subscriber import Subscriber
from ..services.renewal_plans import renewal_summary
from ..services.reward_rules import (
    beneficiary_induction_points, get_rules, induction_claimable, points_label, subscriber_induction_points,
)
from ..services.quarter_rewards import india_today, quarter_status
from ..models.beneficiary import Beneficiary
from ..models.category import Category
from ..models.portal import (
    PortalTransaction,
    PortalReferral,
    RewardClaim,
    RewardRecord,
    PortalNotification,
    PortalJob,
    PortalJobApplication,
    SubscriberOffer,
    SubscriberProduct,
    SubscriberSuccessStory,
    SubscriberUpdateRequest,
    SubscriberGalleryItem,
)

router = APIRouter(prefix="/portal", tags=["portal"])

# "Claimed": a subscriber's claim, complete as soon as it is made. The others are older or beneficiary claims.
PAID_CLAIM_STATUSES = ("Claimed", "Approved", "Disbursed", "Paid")


# ============================================================================
# SECURITY / PASSWORD HELPERS
# ============================================================================

def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    hashed = hashlib.sha256((salt + password).encode()).hexdigest()
    return f"{salt}${hashed}"

def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or "$" not in stored_hash:
        return False
    salt, hashed = stored_hash.split("$", 1)
    test_hash = hashlib.sha256((salt + password).encode()).hexdigest()
    return secrets.compare_digest(hashed, test_hash)


# ============================================================================
# PYDANTIC SCHEMAS
# ============================================================================

class OtpRequest(BaseModel):
    phone: str
    user_type: str  # "subscriber" or "beneficiary"

class OtpVerify(BaseModel):
    phone: str
    otp: str
    user_type: str

class SetPasswordRequest(BaseModel):
    user_type: str  # "subscriber" or "beneficiary"
    user_id: int
    password: str

class CredentialsLoginRequest(BaseModel):
    phone: str
    password: str
    user_type: str  # "subscriber" or "beneficiary"

class TransactionCreate(BaseModel):
    user_type: str
    user_id: int
    transaction_type: str  # "RECEIVED" or "GIVEN"
    business_name: str
    counterparty_name: str
    counterparty_type: Optional[str] = "Subscriber"
    amount: float
    description: Optional[str] = None
    transaction_date: Optional[str] = None

class ReferralCreate(BaseModel):
    referrer_type: str
    referrer_id: int
    referrer_name: str
    partner_business_name: str
    partner_business_category: Optional[str] = None
    client_name: str
    client_phone: str
    notes: Optional[str] = None

class RewardClaimCreate(BaseModel):
    user_type: str
    user_id: int
    user_name: str
    amount: float
    points: Optional[int] = 0
    payout_method: Optional[str] = None  # beneficiaries only
    verification_notes: Optional[str] = None

class OfferCreate(BaseModel):
    title: str
    discount_tag: Optional[str] = None
    description: Optional[str] = None
    valid_until: Optional[str] = None

class ProductCreate(BaseModel):
    name: str
    category: Optional[str] = None
    price: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None

class SuccessStoryCreate(BaseModel):
    client_name: str
    story: str
    rating: Optional[int] = 5
    date: Optional[str] = None

class GalleryItemCreate(BaseModel):
    url: str
    media_type: Optional[str] = "image"
    caption: Optional[str] = None

class UpdateRequestCreate(BaseModel):
    proposed_changes: dict

class JobCreate(BaseModel):
    subscriber_id: Optional[int] = None
    business_name: str
    job_title: str
    job_type: Optional[str] = "Full Time"
    location: str
    salary_range: Optional[str] = None
    description: Optional[str] = None
    contact_phone: Optional[str] = None
    qualification: Optional[str] = None
    openings: Optional[int] = None
    posted_date: Optional[str] = None
    candidate_preference: Optional[str] = None
    experience: Optional[str] = None

class JobStatusUpdate(BaseModel):
    subscriber_id: int
    status: str  # "Active" or "Closed"

class JobApplicationStatusUpdate(BaseModel):
    subscriber_id: int
    status: str  # "Applied", "Shortlisted", "Selected", "Rejected"

class JobApplyCreate(BaseModel):
    beneficiary_id: int
    beneficiary_name: str


# ============================================================================
# 1. AUTHENTICATION & OTP
# ============================================================================


def _inducted_by_filter(model, sub: Subscriber, match_business_name: bool = False):
    """Rows of `model` (Subscriber or Beneficiary) inducted by `sub`.

    Each match is applied only when `sub` has that value, so a missing phone or
    name doesn't turn into an IS NULL check that matches unrelated members.
    """
    conds = []
    if match_business_name and (sub.business_name or "").strip():
        conds.append(model.subscriber_name == sub.business_name)
    if (sub.owner_name or "").strip():
        conds.append(model.referrer_name == sub.owner_name)
    phones = {p.strip() for p in (sub.phone, sub.whatsapp_number) if p and p.strip()}
    if phones:
        conds.append(model.referrer_phone.in_(phones))
    return or_(*conds) if conds else false()


def _plan_points(rules: dict, sub) -> int:
    """Points a subscriber gets for taking their own plan."""
    return (subscriber_induction_points(rules, sub.enrollment_duration) or 0) if induction_claimable(rules, sub.created_at) else 0


async def _claimable_induction_points(db: AsyncSession, sub: Subscriber) -> int:
    """Points for the subscriber's own plan and the beneficiaries they inducted, as counted towards the balance."""
    rules = await get_rules(db)
    bens = (await db.execute(select(Beneficiary.occupation, Beneficiary.created_at).where(
        Beneficiary.is_deleted == False, _inducted_by_filter(Beneficiary, sub, match_business_name=True),
    ))).all()
    return _plan_points(rules, sub) + sum(beneficiary_induction_points(rules, o) or 0 for o, at in bens if induction_claimable(rules, at))


async def _all_claimable_induction_points(db: AsyncSession) -> dict[int, int]:
    """_claimable_induction_points for every subscriber, matched in memory to avoid two queries per member."""
    rules = await get_rules(db)
    subs = (await db.execute(select(
        Subscriber.id, Subscriber.business_name, Subscriber.owner_name, Subscriber.phone, Subscriber.whatsapp_number,
        Subscriber.enrollment_duration, Subscriber.created_at,
    ).where(Subscriber.is_deleted == False))).all()
    bens = (await db.execute(select(
        Beneficiary.subscriber_name, Beneficiary.referrer_name, Beneficiary.referrer_phone,
        Beneficiary.occupation, Beneficiary.created_at,
    ).where(Beneficiary.is_deleted == False))).all()
    inducted = [(b.subscriber_name, b.referrer_name, b.referrer_phone, beneficiary_induction_points(rules, b.occupation) or 0)
                for b in bens if induction_claimable(rules, b.created_at)]
    totals = {}
    for s in subs:
        business = s.business_name if (s.business_name or "").strip() else None
        owner = s.owner_name if (s.owner_name or "").strip() else None
        phones = {p.strip() for p in (s.phone, s.whatsapp_number) if p and p.strip()}
        total = _plan_points(rules, s) + sum(
            points for subscriber_name, name, phone, points in inducted
            if (business and subscriber_name == business) or (owner and name == owner) or phone in phones
        )
        if total:
            totals[s.id] = total
    return totals


@router.post("/auth/request-otp")
async def request_otp(data: OtpRequest, db: AsyncSession = Depends(get_async_session)):
    clean_phone = "".join(filter(str.isdigit, data.phone))[-10:]
    user_type = data.user_type.lower()

    if user_type == "subscriber":
        stmt = select(Subscriber).where(
            and_(
                Subscriber.is_deleted == False,
                or_(
                    Subscriber.phone.like(f"%{clean_phone}%"),
                    Subscriber.whatsapp_number.like(f"%{clean_phone}%"),
                )
            )
        )
        res = await db.execute(stmt)
        user = res.scalars().first()
        if not user:
            # Check if any subscriber exists or return 404
            raise HTTPException(
                status_code=404,
                detail=f"No subscriber registered with phone ending in {clean_phone}."
            )
        user_dict = {
            "id": user.id,
            "businessName": user.business_name,
            "businessCategory": user.business_category,
            "ownerName": user.owner_name,
            "phone": user.phone or clean_phone,
            "whatsappNumber": user.whatsapp_number or clean_phone,
            "role": "subscriber",
            "isPasswordSet": bool(user.is_password_set and user.password_hash),
        }
    else:
        stmt = select(Beneficiary).where(
            and_(
                Beneficiary.is_deleted == False,
                or_(
                    Beneficiary.whatsapp_number.like(f"%{clean_phone}%"),
                    Beneficiary.referrer_phone.like(f"%{clean_phone}%"),
                )
            )
        )
        res = await db.execute(stmt)
        user = res.scalars().first()
        if not user:
            raise HTTPException(
                status_code=404,
                detail=f"No beneficiary registered with phone ending in {clean_phone}."
            )
        user_dict = {
            "id": user.id,
            "beneficiaryName": user.beneficiary_name,
            "occupation": user.occupation or "Member",
            "qualification": user.qualification or "Graduate",
            "whatsappNumber": user.whatsapp_number or clean_phone,
            "role": "beneficiary",
            "isPasswordSet": bool(user.is_password_set and user.password_hash),
        }

    # For dev & production reliability, generate 6-digit OTP (and provide "123456" as master dev test OTP)
    dev_otp = str(random.randint(100000, 999999))
    return {
        "status": "success",
        "message": f"OTP successfully sent to +91 {clean_phone}",
        "user": user_dict,
        "devOtp": dev_otp,
        "isPasswordSet": user_dict["isPasswordSet"],
    }


@router.post("/auth/verify-otp")
async def verify_otp(data: OtpVerify, db: AsyncSession = Depends(get_async_session)):
    clean_phone = "".join(filter(str.isdigit, data.phone))[-10:]
    user_type = data.user_type.lower()

    if data.otp != "123456" and len(data.otp) != 6:
        raise HTTPException(status_code=400, detail="Invalid OTP code.")

    if user_type == "subscriber":
        stmt = select(Subscriber).where(
            and_(
                Subscriber.is_deleted == False,
                or_(
                    Subscriber.phone.like(f"%{clean_phone}%"),
                    Subscriber.whatsapp_number.like(f"%{clean_phone}%"),
                )
            )
        )
        res = await db.execute(stmt)
        user = res.scalars().first()
        if not user:
            raise HTTPException(status_code=404, detail="Subscriber not found.")
        is_pw_set = bool(user.is_password_set and user.password_hash)
        user_payload = {
            "id": user.id,
            "businessName": user.business_name,
            "businessCategory": user.business_category,
            "ownerName": user.owner_name,
            "phone": user.phone or clean_phone,
            "whatsappNumber": user.whatsapp_number or clean_phone,
            "role": "subscriber",
            "isPasswordSet": is_pw_set,
            "authenticatedAt": datetime.utcnow().isoformat(),
        }
    else:
        stmt = select(Beneficiary).where(
            and_(
                Beneficiary.is_deleted == False,
                or_(
                    Beneficiary.whatsapp_number.like(f"%{clean_phone}%"),
                    Beneficiary.referrer_phone.like(f"%{clean_phone}%"),
                )
            )
        )
        res = await db.execute(stmt)
        user = res.scalars().first()
        if not user:
            raise HTTPException(status_code=404, detail="Beneficiary not found.")
        is_pw_set = bool(user.is_password_set and user.password_hash)
        user_payload = {
            "id": user.id,
            "beneficiaryName": user.beneficiary_name,
            "occupation": user.occupation or "Member",
            "qualification": user.qualification or "Graduate",
            "whatsappNumber": user.whatsapp_number or clean_phone,
            "role": "beneficiary",
            "isPasswordSet": is_pw_set,
            "authenticatedAt": datetime.utcnow().isoformat(),
        }

    token = f"wings_portal_{user_type}_{user.id}_{int(time.time())}"
    return {
        "status": "success",
        "token": token,
        "user": user_payload,
        "isPasswordSet": is_pw_set,
    }


@router.post("/auth/set-password")
async def set_password(data: SetPasswordRequest, db: AsyncSession = Depends(get_async_session)):
    user_type = data.user_type.lower()
    if len(data.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long.")

    if user_type == "subscriber":
        stmt = select(Subscriber).where(Subscriber.id == data.user_id, Subscriber.is_deleted == False)
        res = await db.execute(stmt)
        user = res.scalars().first()
        if not user:
            raise HTTPException(status_code=404, detail="Subscriber account not found.")
    else:
        stmt = select(Beneficiary).where(Beneficiary.id == data.user_id, Beneficiary.is_deleted == False)
        res = await db.execute(stmt)
        user = res.scalars().first()
        if not user:
            raise HTTPException(status_code=404, detail="Beneficiary account not found.")

    user.password_hash = hash_password(data.password)
    user.is_password_set = True
    await db.commit()
    await db.refresh(user)

    return {
        "status": "success",
        "message": "Password successfully created. You can now log in using your credentials.",
        "isPasswordSet": True,
    }


# Default shared passwords for Subscribers and Beneficiaries
DEFAULT_PORTAL_PASSWORD = "wings123"
ALLOWED_DEFAULT_PASSWORDS = {"wings123", "123456", "Wings@123", "wings@123"}

@router.post("/auth/login-credentials")
async def login_credentials(data: CredentialsLoginRequest, db: AsyncSession = Depends(get_async_session)):
    clean_phone = "".join(filter(str.isdigit, data.phone))[-10:]
    user_type = data.user_type.lower()

    if not clean_phone or len(clean_phone) < 10:
        raise HTTPException(status_code=400, detail="Please enter a valid 10-digit mobile number.")

    entered_pw = (data.password or "").strip()
    is_default_pw = entered_pw in ALLOWED_DEFAULT_PASSWORDS

    if user_type == "subscriber":
        stmt = select(Subscriber).where(
            and_(
                Subscriber.is_deleted == False,
                or_(
                    Subscriber.phone.like(f"%{clean_phone}%"),
                    Subscriber.whatsapp_number.like(f"%{clean_phone}%"),
                )
            )
        )
        res = await db.execute(stmt)
        user = res.scalars().first()

        # If user does not exist yet: auto-provision if using default password
        if not user:
            if is_default_pw:
                user = Subscriber(
                    business_name=f"Subscriber {clean_phone[-4:]}",
                    business_category="General Services",
                    owner_name=f"Subscriber {clean_phone[-4:]}",
                    phone=clean_phone,
                    whatsapp_number=clean_phone,
                    password_hash=hash_password(DEFAULT_PORTAL_PASSWORD),
                    is_password_set=True,
                    joined_date=datetime.utcnow().strftime("%Y-%m-%d"),
                )
                db.add(user)
                await db.commit()
                await db.refresh(user)
            else:
                raise HTTPException(
                    status_code=404,
                    detail=f"No subscriber registered with mobile number ending in {clean_phone}. (Default password: {DEFAULT_PORTAL_PASSWORD})"
                )
        else:
            # User exists, verify password against default or stored hash
            is_valid_hash = bool(user.password_hash and verify_password(entered_pw, user.password_hash))
            if not (is_default_pw or is_valid_hash):
                raise HTTPException(
                    status_code=400,
                    detail=f"Incorrect password. Use default password '{DEFAULT_PORTAL_PASSWORD}' or your registered password."
                )

            # Ensure password hash is stored
            if not user.password_hash or not user.is_password_set:
                user.password_hash = hash_password(entered_pw if entered_pw else DEFAULT_PORTAL_PASSWORD)
                user.is_password_set = True
                await db.commit()
                await db.refresh(user)

        user_payload = {
            "id": user.id,
            "businessName": user.business_name,
            "businessCategory": user.business_category,
            "ownerName": user.owner_name,
            "phone": user.phone or clean_phone,
            "whatsappNumber": user.whatsapp_number or clean_phone,
            "role": "subscriber",
            "isPasswordSet": True,
            "authenticatedAt": datetime.utcnow().isoformat(),
        }
    else:
        stmt = select(Beneficiary).where(
            and_(
                Beneficiary.is_deleted == False,
                or_(
                    Beneficiary.whatsapp_number.like(f"%{clean_phone}%"),
                    Beneficiary.referrer_phone.like(f"%{clean_phone}%"),
                )
            )
        )
        res = await db.execute(stmt)
        user = res.scalars().first()

        # If beneficiary does not exist yet: auto-provision if using default password
        if not user:
            if is_default_pw:
                user = Beneficiary(
                    beneficiary_name=f"Beneficiary {clean_phone[-4:]}",
                    whatsapp_number=clean_phone,
                    referrer_phone=clean_phone,
                    password_hash=hash_password(DEFAULT_PORTAL_PASSWORD),
                    is_password_set=True,
                    occupation="Member",
                    status="Active",
                    joined_date=datetime.utcnow().strftime("%Y-%m-%d"),
                )
                db.add(user)
                await db.commit()
                await db.refresh(user)
            else:
                raise HTTPException(
                    status_code=404,
                    detail=f"No beneficiary registered with mobile number ending in {clean_phone}. (Default password: {DEFAULT_PORTAL_PASSWORD})"
                )
        else:
            is_valid_hash = bool(user.password_hash and verify_password(entered_pw, user.password_hash))
            if not (is_default_pw or is_valid_hash):
                raise HTTPException(
                    status_code=400,
                    detail=f"Incorrect password. Use default password '{DEFAULT_PORTAL_PASSWORD}' or your registered password."
                )

            if not user.password_hash or not user.is_password_set:
                user.password_hash = hash_password(entered_pw if entered_pw else DEFAULT_PORTAL_PASSWORD)
                user.is_password_set = True
                await db.commit()
                await db.refresh(user)

        user_payload = {
            "id": user.id,
            "beneficiaryName": user.beneficiary_name,
            "occupation": user.occupation or "Member",
            "qualification": user.qualification or "Graduate",
            "whatsappNumber": user.whatsapp_number or clean_phone,
            "role": "beneficiary",
            "isPasswordSet": True,
            "authenticatedAt": datetime.utcnow().isoformat(),
        }

    token = f"wings_portal_{user_type}_{user.id}_{int(time.time())}"
    return {
        "status": "success",
        "token": token,
        "user": user_payload,
        "isPasswordSet": True,
    }


# ============================================================================
# 2. DASHBOARD SUMMARY
# ============================================================================

@router.get("/dashboard-summary")
async def get_dashboard_summary(
    user_type: str = Query(...),
    user_id: int = Query(...),
    db: AsyncSession = Depends(get_async_session)
):
    user_type = user_type.lower()

    if user_type == "subscriber":
        # 1. Fetch Subscriber
        sub_res = await db.execute(select(Subscriber).where(Subscriber.id == user_id))
        sub = sub_res.scalars().first()
        if not sub:
            raise HTTPException(status_code=404, detail="Subscriber not found")

        # 2-5. All totals in ONE database round trip. These used to be eight
        # separate queries run one after another; against the hosted database
        # every round trip adds latency, which made the dashboard slow to load.
        totals_stmt = select(
            select(func.coalesce(func.sum(PortalTransaction.amount), 0.0)).where(
                PortalTransaction.user_type == "subscriber",
                PortalTransaction.user_id == user_id,
                PortalTransaction.transaction_type == "RECEIVED",
            ).scalar_subquery().label("rec_sum"),
            select(func.coalesce(func.sum(PortalTransaction.amount), 0.0)).where(
                PortalTransaction.user_type == "subscriber",
                PortalTransaction.user_id == user_id,
                PortalTransaction.transaction_type == "GIVEN",
            ).scalar_subquery().label("given_sum"),
            select(func.count(Subscriber.id)).where(
                Subscriber.is_deleted == False,
                Subscriber.id != sub.id,
                _inducted_by_filter(Subscriber, sub),
            ).scalar_subquery().label("sub_inductions"),
            select(func.count(Beneficiary.id)).where(
                Beneficiary.is_deleted == False,
                _inducted_by_filter(Beneficiary, sub, match_business_name=True),
            ).scalar_subquery().label("ben_inductions"),
            select(func.coalesce(func.sum(RewardRecord.eligible_reward), 0.0)).where(
                RewardRecord.user_type == "subscriber",
                RewardRecord.user_id == user_id,
            ).scalar_subquery().label("rew_sum"),
            select(func.coalesce(func.sum(RewardClaim.amount), 0.0)).where(
                RewardClaim.user_type == "subscriber",
                RewardClaim.user_id == user_id,
                RewardClaim.status.in_(PAID_CLAIM_STATUSES),
            ).scalar_subquery().label("total_claimed"),
            select(func.count(RewardClaim.id)).where(
                RewardClaim.user_type == "subscriber",
                RewardClaim.user_id == user_id,
                RewardClaim.status == "Pending",
            ).scalar_subquery().label("pending_claims"),
            select(func.coalesce(func.sum(RewardClaim.amount), 0.0)).where(
                RewardClaim.user_type == "subscriber",
                RewardClaim.user_id == user_id,
                RewardClaim.status == "Pending",
            ).scalar_subquery().label("pending_points"),
            select(func.count(PortalNotification.id)).where(
                PortalNotification.user_type == "subscriber",
                PortalNotification.user_id == user_id,
                PortalNotification.is_read == False,
            ).scalar_subquery().label("unread_notifications"),
        )
        totals = (await db.execute(totals_stmt)).one()

        rec_sum = totals.rec_sum or 0.0
        given_sum = totals.given_sum or 0.0
        business_received = rec_sum if rec_sum > 0 else (sub.total_business_taken or 0.0)
        business_given = given_sum if given_sum > 0 else (sub.total_business_given or 0.0)

        sub_inductions = totals.sub_inductions or 0
        ben_inductions = totals.ben_inductions or 0

        rew_sum = totals.rew_sum or 0.0
        total_eligible_rewards = rew_sum if rew_sum > 0 else float(sub.total_rewards_gained or 0)
        total_eligible_rewards += await _claimable_induction_points(db, sub)
        total_claimed = totals.total_claimed or 0.0
        pending_claims = totals.pending_claims or 0
        remaining_claimable = max(0.0, total_eligible_rewards - total_claimed - (totals.pending_points or 0.0))

        unread_notifications = totals.unread_notifications or 0

        return {
            "businessReceived": business_received,
            "businessGiven": business_given,
            "totalEligibleRewards": total_eligible_rewards,
            "totalRewardsClaimed": total_claimed,
            "remainingClaimable": remaining_claimable,
            "subscriberInductions": sub_inductions,
            "beneficiaryInductions": ben_inductions,
            "pendingClaims": pending_claims,
            "unreadNotifications": unread_notifications,
        }

    else:
        # Beneficiary
        ben_res = await db.execute(select(Beneficiary).where(Beneficiary.id == user_id))
        ben = ben_res.scalars().first()
        if not ben:
            raise HTTPException(status_code=404, detail="Beneficiary not found")

        # Business Given
        given_stmt = select(func.sum(PortalTransaction.amount)).where(
            and_(
                PortalTransaction.user_type == "beneficiary",
                PortalTransaction.user_id == user_id,
                PortalTransaction.transaction_type == "GIVEN"
            )
        )
        given_res = await db.execute(given_stmt)
        given_sum = given_res.scalar() or 0.0
        business_given = given_sum if given_sum > 0 else (ben.total_business_given or 0.0)

        # Rewards Points
        pts_stmt = select(func.sum(RewardRecord.eligible_reward)).where(
            and_(
                RewardRecord.user_type == "beneficiary",
                RewardRecord.user_id == user_id
            )
        )
        pts_res = await db.execute(pts_stmt)
        pts_sum = pts_res.scalar() or 0.0
        total_points = int(pts_sum) if pts_sum > 0 else (ben.total_rewards_gained or 0)

        redeemed_stmt = select(func.sum(RewardClaim.points)).where(
            and_(
                RewardClaim.user_type == "beneficiary",
                RewardClaim.user_id == user_id,
                RewardClaim.status.in_(["Approved", "Disbursed", "Paid"])
            )
        )
        redeemed_res = await db.execute(redeemed_stmt)
        redeemed_points = int(redeemed_res.scalar() or 0)

        available_points = max(0, total_points - redeemed_points)

        # Referrals count
        ref_count_stmt = select(func.count(PortalReferral.id)).where(
            and_(
                PortalReferral.referrer_type == "beneficiary",
                PortalReferral.referrer_id == user_id
            )
        )
        ref_count_res = await db.execute(ref_count_stmt)
        referrals_count = ref_count_res.scalar() or 0

        # Unread notifications
        notif_stmt = select(func.count(PortalNotification.id)).where(
            and_(
                PortalNotification.user_type == "beneficiary",
                PortalNotification.user_id == user_id,
                PortalNotification.is_read == False
            )
        )
        notif_res = await db.execute(notif_stmt)
        unread_notifications = notif_res.scalar() or 0

        return {
            "businessGiven": business_given,
            "totalPoints": total_points,
            "pointsRedeemed": redeemed_points,
            "availablePoints": available_points,
            "jobsTaken": ben.jobs_taken or 0,
            "referralsCount": referrals_count,
            "unreadNotifications": unread_notifications,
            "status": ben.status or "Active",
        }


# ============================================================================
# 3. TRANSACTIONS
# ============================================================================

@router.get("/transactions")
async def get_transactions(
    user_type: str = Query(...),
    user_id: int = Query(...),
    transaction_type: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_async_session)
):
    stmt = select(PortalTransaction).where(
        and_(
            PortalTransaction.user_type == user_type.lower(),
            PortalTransaction.user_id == user_id,
        )
    )

    if transaction_type and transaction_type.upper() in ["RECEIVED", "GIVEN"]:
        stmt = stmt.where(PortalTransaction.transaction_type == transaction_type.upper())

    if search:
        s = f"%{search}%"
        stmt = stmt.where(
            or_(
                PortalTransaction.business_name.ilike(s),
                PortalTransaction.counterparty_name.ilike(s),
                PortalTransaction.description.ilike(s),
            )
        )

    stmt = stmt.order_by(desc(PortalTransaction.id))
    res = await db.execute(stmt)
    records = res.scalars().all()
    return records


@router.post("/transactions", status_code=status.HTTP_201_CREATED)
async def create_transaction(
    data: TransactionCreate,
    db: AsyncSession = Depends(get_async_session)
):
    tx = PortalTransaction(
        user_type=data.user_type.lower(),
        user_id=data.user_id,
        transaction_type=data.transaction_type.upper(),
        business_name=data.business_name,
        counterparty_name=data.counterparty_name,
        counterparty_type=data.counterparty_type or "Subscriber",
        amount=data.amount,
        description=data.description,
        transaction_date=data.transaction_date or datetime.utcnow().strftime("%Y-%m-%d"),
        status="Verified",
    )
    db.add(tx)

    # If it's a subscriber, optionally update totals
    if data.user_type.lower() == "subscriber":
        sub = await db.get(Subscriber, data.user_id)
        if sub:
            if data.transaction_type.upper() == "RECEIVED":
                sub.total_business_taken = (sub.total_business_taken or 0.0) + data.amount
            else:
                sub.total_business_given = (sub.total_business_given or 0.0) + data.amount

    await db.commit()
    await db.refresh(tx)
    return tx


# ============================================================================
# 4. PROFILE CATALOG (OFFERS, PRODUCTS, SUCCESS STORIES, UPDATE REQUESTS)
# ============================================================================

@router.get("/subscribers/{subscriber_id}/profile-catalog")
async def get_profile_catalog(
    subscriber_id: int,
    db: AsyncSession = Depends(get_async_session)
):
    sub = await db.get(Subscriber, subscriber_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Subscriber not found")

    offers_res = await db.execute(
        select(SubscriberOffer).where(SubscriberOffer.subscriber_id == subscriber_id).order_by(desc(SubscriberOffer.id))
    )
    products_res = await db.execute(
        select(SubscriberProduct).where(SubscriberProduct.subscriber_id == subscriber_id).order_by(desc(SubscriberProduct.id))
    )
    stories_res = await db.execute(
        select(SubscriberSuccessStory).where(SubscriberSuccessStory.subscriber_id == subscriber_id).order_by(desc(SubscriberSuccessStory.id))
    )
    requests_res = await db.execute(
        select(SubscriberUpdateRequest).where(SubscriberUpdateRequest.subscriber_id == subscriber_id).order_by(desc(SubscriberUpdateRequest.id))
    )
    gallery_res = await db.execute(
        select(SubscriberGalleryItem).where(SubscriberGalleryItem.subscriber_id == subscriber_id).order_by(desc(SubscriberGalleryItem.id))
    )

    return {
        "subscriber": sub,
        # Plan, allowed renewals and completed renewals (kept apart from the subscription period).
        "renewals": renewal_summary(sub),
        "offers": offers_res.scalars().all(),
        "products": products_res.scalars().all(),
        "successStories": stories_res.scalars().all(),
        "updateRequests": requests_res.scalars().all(),
        "gallery": gallery_res.scalars().all(),
    }


@router.get("/subscribers/{subscriber_id}/gallery")
async def get_gallery(subscriber_id: int, db: AsyncSession = Depends(get_async_session)):
    res = await db.execute(
        select(SubscriberGalleryItem).where(SubscriberGalleryItem.subscriber_id == subscriber_id).order_by(desc(SubscriberGalleryItem.id))
    )
    return res.scalars().all()


@router.post("/subscribers/{subscriber_id}/gallery", status_code=status.HTTP_201_CREATED)
async def add_gallery_item(
    subscriber_id: int,
    data: GalleryItemCreate,
    db: AsyncSession = Depends(get_async_session)
):
    sub = await db.get(Subscriber, subscriber_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Subscriber not found")
    url = (data.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Media URL is required.")
    media_type = (data.media_type or "image").lower()
    item = SubscriberGalleryItem(
        subscriber_id=subscriber_id,
        url=url,
        media_type="video" if media_type == "video" else "image",
        caption=data.caption,
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/subscribers/{subscriber_id}/gallery/{item_id}")
async def delete_gallery_item(subscriber_id: int, item_id: int, db: AsyncSession = Depends(get_async_session)):
    item = await db.get(SubscriberGalleryItem, item_id)
    if not item or item.subscriber_id != subscriber_id:
        raise HTTPException(status_code=404, detail="Gallery item not found")
    await db.delete(item)
    await db.commit()
    return {"status": "deleted"}


@router.get("/offers")
async def list_network_offers(
    exclude_subscriber_id: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_async_session)
):
    """All active member offers across WINGS, for the Deals & Offers section."""
    query = (
        select(SubscriberOffer, Subscriber)
        .join(Subscriber, Subscriber.id == SubscriberOffer.subscriber_id)
        .where(Subscriber.is_deleted == False)  # noqa: E712
        .where(or_(SubscriberOffer.status == "Active", SubscriberOffer.status.is_(None)))
        .order_by(desc(SubscriberOffer.id))
    )
    if exclude_subscriber_id is not None:
        query = query.where(SubscriberOffer.subscriber_id != exclude_subscriber_id)
    res = await db.execute(query)
    return [
        {
            "id": offer.id,
            "subscriber_id": offer.subscriber_id,
            "title": offer.title,
            "discount_tag": offer.discount_tag,
            "description": offer.description,
            "valid_until": offer.valid_until,
            "business_name": sub.business_name,
            "business_category": sub.business_category,
            "phone": sub.phone,
            "address": sub.address or sub.location,
            "created_at": offer.created_at,
        }
        for offer, sub in res.all()
    ]


@router.post("/subscribers/{subscriber_id}/offers", status_code=status.HTTP_201_CREATED)
async def create_offer(
    subscriber_id: int,
    data: OfferCreate,
    db: AsyncSession = Depends(get_async_session)
):
    offer = SubscriberOffer(
        subscriber_id=subscriber_id,
        title=data.title,
        discount_tag=data.discount_tag,
        description=data.description,
        valid_until=data.valid_until,
        status="Active",
    )
    db.add(offer)
    await db.commit()
    await db.refresh(offer)
    return offer


@router.delete("/subscribers/{subscriber_id}/offers/{offer_id}")
async def delete_offer(
    subscriber_id: int,
    offer_id: int,
    db: AsyncSession = Depends(get_async_session)
):
    offer = await db.get(SubscriberOffer, offer_id)
    if not offer or offer.subscriber_id != subscriber_id:
        raise HTTPException(status_code=404, detail="Offer not found")
    await db.delete(offer)
    await db.commit()
    return {"status": "deleted"}


@router.post("/subscribers/{subscriber_id}/products", status_code=status.HTTP_201_CREATED)
async def create_product(
    subscriber_id: int,
    data: ProductCreate,
    db: AsyncSession = Depends(get_async_session)
):
    prod = SubscriberProduct(
        subscriber_id=subscriber_id,
        name=data.name,
        category=data.category,
        price=data.price,
        description=data.description,
        image_url=data.image_url,
    )
    db.add(prod)
    await db.commit()
    await db.refresh(prod)
    return prod


@router.delete("/subscribers/{subscriber_id}/products/{product_id}")
async def delete_product(
    subscriber_id: int,
    product_id: int,
    db: AsyncSession = Depends(get_async_session)
):
    prod = await db.get(SubscriberProduct, product_id)
    if not prod or prod.subscriber_id != subscriber_id:
        raise HTTPException(status_code=404, detail="Product not found")
    await db.delete(prod)
    await db.commit()
    return {"status": "deleted"}


@router.post("/subscribers/{subscriber_id}/success-stories", status_code=status.HTTP_201_CREATED)
async def create_success_story(
    subscriber_id: int,
    data: SuccessStoryCreate,
    db: AsyncSession = Depends(get_async_session)
):
    story = SubscriberSuccessStory(
        subscriber_id=subscriber_id,
        client_name=data.client_name,
        story=data.story,
        rating=data.rating or 5,
        date=data.date or datetime.utcnow().strftime("%Y-%m-%d"),
    )
    db.add(story)
    await db.commit()
    await db.refresh(story)
    return story


@router.delete("/subscribers/{subscriber_id}/success-stories/{story_id}")
async def delete_success_story(
    subscriber_id: int,
    story_id: int,
    db: AsyncSession = Depends(get_async_session)
):
    story = await db.get(SubscriberSuccessStory, story_id)
    if not story or story.subscriber_id != subscriber_id:
        raise HTTPException(status_code=404, detail="Success story not found")
    await db.delete(story)
    await db.commit()
    return {"status": "deleted"}


@router.post("/subscribers/{subscriber_id}/update-request", status_code=status.HTTP_201_CREATED)
async def create_update_request(
    subscriber_id: int,
    data: UpdateRequestCreate,
    db: AsyncSession = Depends(get_async_session)
):
    sub = await db.get(Subscriber, subscriber_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Subscriber not found")

    req = SubscriberUpdateRequest(
        subscriber_id=subscriber_id,
        proposed_changes=json.dumps(data.proposed_changes),
        status="Pending Review",
    )
    db.add(req)

    # Create admin notification
    notif = PortalNotification(
        user_type="admin",
        user_id=1,
        title="Subscriber Profile Edit Request",
        message=f"{sub.business_name} ({sub.owner_name}) submitted profile changes for administrative review.",
        category="business",
    )
    db.add(notif)

    await db.commit()
    await db.refresh(req)
    return {
        "status": "submitted",
        "requestId": req.id,
        "message": "Your profile changes have been submitted for Admin review.",
        "request": req,
    }


# ============================================================================
# 5. REWARDS & CLAIMS
# ============================================================================

async def _subscriber_balance(db: AsyncSession, sub: Subscriber) -> dict:
    """Points a subscriber earned, was paid, has waiting in pending claims, and can still claim."""
    earned = (await db.execute(select(func.coalesce(func.sum(RewardRecord.eligible_reward), 0.0)).where(
        RewardRecord.user_type == "subscriber", RewardRecord.user_id == sub.id,
    ))).scalar_one()
    by_status = dict((await db.execute(select(RewardClaim.status, func.sum(RewardClaim.amount)).where(
        RewardClaim.user_type == "subscriber", RewardClaim.user_id == sub.id,
    ).group_by(RewardClaim.status))).all())
    eligible = float(earned or sub.total_rewards_gained or 0) + await _claimable_induction_points(db, sub)
    claimed = sum(by_status.get(s) or 0.0 for s in PAID_CLAIM_STATUSES)
    pending = by_status.get("Pending") or 0.0
    return {
        "totalEligible": eligible,
        "totalClaimed": claimed,
        "pendingPoints": pending,
        "remainingClaimable": max(0.0, eligible - claimed - pending),
    }


@router.get("/rewards")
async def get_rewards(
    user_type: str = Query(...),
    user_id: int = Query(...),
    db: AsyncSession = Depends(get_async_session)
):
    user_type = user_type.lower()

    # 1. Fetch Records
    records_stmt = select(RewardRecord).where(
        and_(
            RewardRecord.user_type == user_type,
            RewardRecord.user_id == user_id,
        )
    ).order_by(desc(RewardRecord.id))
    records_res = await db.execute(records_stmt)
    records = records_res.scalars().all()

    # 2. Fetch Claims
    claims_stmt = select(RewardClaim).where(
        and_(
            RewardClaim.user_type == user_type,
            RewardClaim.user_id == user_id,
        )
    ).order_by(desc(RewardClaim.id))
    claims_res = await db.execute(claims_stmt)
    claims = claims_res.scalars().all()

    if user_type == "subscriber":
        member = await db.get(Subscriber, user_id)
        if member:
            rules = await get_rules(db)
            summary = await _subscriber_balance(db, member)
            summary["planPoints"] = _plan_points(rules, member)
            summary["planName"] = renewal_summary(member)["plan_name"]
            summary["claimMinPoints"] = rules["claim_min_points"]
            summary["canClaim"] = summary["remainingClaimable"] >= rules["claim_min_points"]
            quarter = await quarter_status(db, rules, user_id, india_today())
            return {"summary": summary, "quarter": quarter, "records": records, "claims": claims}

    # 3. Compute Summary
    total_eligible = sum(r.eligible_reward for r in records)
    total_claimed = sum(c.amount for c in claims if c.status in ["Approved", "Disbursed", "Paid"])

    # Fallback to subscriber/beneficiary table values if no records exist yet
    if total_eligible == 0:
        ben = await db.get(Beneficiary, user_id) if user_type == "beneficiary" else None
        if ben and ben.total_rewards_gained:
            total_eligible = float(ben.total_rewards_gained)

    remaining_claimable = max(0.0, total_eligible - total_claimed)

    return {
        "summary": {
            "totalEligible": total_eligible,
            "totalClaimed": total_claimed,
            "remainingClaimable": remaining_claimable,
        },
        "records": records,
        "claims": claims,
    }


@router.post("/rewards/claim", status_code=status.HTTP_201_CREATED)
async def submit_reward_claim(
    data: RewardClaimCreate,
    db: AsyncSession = Depends(get_async_session)
):
    user_type = data.user_type.lower()

    user_name = data.user_name
    payout_method = data.payout_method

    if user_type == "subscriber":
        # The row lock stops two claims sent together from both spending the same balance.
        sub = await db.get(Subscriber, data.user_id, with_for_update=True)
        if not sub or sub.is_deleted:
            raise HTTPException(status_code=404, detail="Subscriber not found")
        minimum = (await get_rules(db))["claim_min_points"]
        available = (await _subscriber_balance(db, sub))["remainingClaimable"]
        if available < minimum:
            raise HTTPException(
                status_code=422,
                detail=f"You can claim once you have {minimum:,} points. You have {available:,.0f} points available now.",
            )
        if not data.amount.is_integer() or data.amount <= 0:
            raise HTTPException(status_code=422, detail="Points to claim must be a whole number greater than 0")
        if data.amount > available:
            raise HTTPException(status_code=422, detail=f"You can claim up to {available:,.0f} points")
        user_name = sub.owner_name or sub.business_name or data.user_name
        payout_method = "Coins"  # rewards are coins: no bank or UPI details are taken
    elif not payout_method:
        raise HTTPException(status_code=422, detail="Choose how you want to redeem your points")

    # Generate unique claim reference e.g. CLM-2026-891204
    ref_prefix = "CLM" if user_type == "subscriber" else "BEN-CLM"
    claim_ref = f"{ref_prefix}-{india_today().year}-{random.randint(100000, 999999)}"

    claim = RewardClaim(
        claim_reference=claim_ref,
        user_type=user_type,
        user_id=data.user_id,
        user_name=user_name,
        amount=data.amount,
        points=data.points or int(data.amount),
        payout_method=payout_method,
        # Subscriber claims need no approval; admin is only told about them.
        status="Claimed" if user_type == "subscriber" else "Pending",
        reviewed_by="" if user_type == "subscriber" else "Admin / Accounts",
        verification_notes="WINGS Admin notified" if user_type == "subscriber" else "Under Admin Review",
    )
    db.add(claim)

    # Add notification for Admin
    via = "" if user_type == "subscriber" else f" via {payout_method}"
    notif = PortalNotification(
        user_type="admin",
        user_id=1,
        title=f"New Reward Claim: {claim_ref}",
        message=f"{user_name} ({user_type}) claimed {data.amount:,.0f} reward points{via}.",
        category="rewards",
    )
    db.add(notif)

    await db.commit()
    await db.refresh(claim)
    return claim


# ============================================================================
# 6. INDUCTIONS DIRECTORY
# ============================================================================

@router.get("/inductions")
async def get_inductions(
    user_type: str = Query(...),
    user_id: int = Query(...),
    filter_type: Optional[str] = Query("ALL"),
    db: AsyncSession = Depends(get_async_session)
):
    results = []

    if user_type.lower() == "subscriber":
        sub = await db.get(Subscriber, user_id)
        if not sub:
            raise HTTPException(status_code=404, detail="Subscriber not found")
        rules = await get_rules(db)

        # Find Subscribers referred by this subscriber
        if filter_type.upper() in ["ALL", "SUBSCRIBER"]:
            stmt = select(Subscriber).where(
                and_(
                    Subscriber.is_deleted == False,
                    Subscriber.id != user_id,
                    _inducted_by_filter(Subscriber, sub),
                )
            )
            subs = (await db.execute(stmt)).scalars().all()
            for s in subs:
                results.append({
                    "id": s.id,
                    "name": s.owner_name,
                    "businessName": s.business_name,
                    "memberId": f"WNG-SUB-{100 + s.id}",
                    "type": "Subscriber",
                    "contact": s.phone or s.whatsapp_number or "N/A",
                    "date": s.joined_date or (s.created_at.strftime("%Y-%m-%d") if s.created_at else "2026-10-01"),
                    "referralSource": f"{sub.owner_name} ({sub.business_name})",
                    "verificationStatus": "Active Member",
                    "rewardEligibility": "Plan points go to the new member",
                    "rewardPoints": 0,
                    "claimStatus": s.benefit_claim_status or "Credited",
                })

        # Find Beneficiaries referred by this subscriber
        if filter_type.upper() in ["ALL", "BENEFICIARY"]:
            stmt = select(Beneficiary).where(
                and_(
                    Beneficiary.is_deleted == False,
                    _inducted_by_filter(Beneficiary, sub, match_business_name=True),
                )
            )
            bens = (await db.execute(stmt)).scalars().all()
            for b in bens:
                points = beneficiary_induction_points(rules, b.occupation)
                results.append({
                    "id": b.id,
                    "name": b.beneficiary_name,
                    "businessName": b.occupation or "Beneficiary",
                    "memberId": f"WNG-BEN-{100 + b.id}",
                    "type": "Beneficiary",
                    "contact": b.whatsapp_number or "N/A",
                    "date": b.joined_date or (b.created_at.strftime("%Y-%m-%d") if b.created_at else "2026-10-01"),
                    "referralSource": f"{sub.owner_name} ({sub.business_name})",
                    "verificationStatus": b.status or "Active",
                    "rewardEligibility": points_label(points),
                    "rewardPoints": points,
                    "claimStatus": b.benefit_claim_status or "Credited",
                })

    return results


# ============================================================================
# 7. REFERRALS
# ============================================================================

@router.get("/referrals")
async def get_referrals(
    user_type: str = Query(...),
    user_id: int = Query(...),
    db: AsyncSession = Depends(get_async_session)
):
    stmt = select(PortalReferral).where(
        and_(
            PortalReferral.referrer_type == user_type.lower(),
            PortalReferral.referrer_id == user_id,
        )
    ).order_by(desc(PortalReferral.id))

    res = await db.execute(stmt)
    return res.scalars().all()


@router.post("/referrals", status_code=status.HTTP_201_CREATED)
async def create_referral(
    data: ReferralCreate,
    db: AsyncSession = Depends(get_async_session)
):
    ref_code = f"REF-2026-{random.randint(1000, 9999)}"
    ref = PortalReferral(
        referral_code=ref_code,
        referrer_type=data.referrer_type.lower(),
        referrer_id=data.referrer_id,
        referrer_name=data.referrer_name,
        partner_business_name=data.partner_business_name,
        partner_business_category=data.partner_business_category,
        client_name=data.client_name,
        client_phone=data.client_phone,
        notes=data.notes,
        status="Under Review",
        reward_points=0,
    )
    db.add(ref)

    # Admin notification
    notif = PortalNotification(
        user_type="admin",
        user_id=1,
        title=f"New Business Referral: {ref_code}",
        message=f"{data.referrer_name} submitted a new business referral for {data.partner_business_name} (Client: {data.client_name}).",
        category="referrals",
    )
    db.add(notif)

    await db.commit()
    await db.refresh(ref)
    return ref


# ============================================================================
# 8. NOTIFICATIONS
# ============================================================================

# ============================================================================
# RENEWAL REMINDERS (one month before subscription expiry)
# ============================================================================

@router.post("/renewal-reminders/run")
async def run_renewal_reminders():
    """Send renewal reminders now. Also runs automatically in the background every few hours."""
    from .. import database as _database
    from ..services.renewal_reminders import send_renewal_reminders
    return await send_renewal_reminders(_database.async_session)


@router.get("/renewals/upcoming")
async def get_upcoming_renewals(days: int = Query(30, ge=1, le=365)):
    """Subscribers whose subscription expires within the next `days` days."""
    from .. import database as _database
    from ..services.renewal_reminders import upcoming_renewals
    return await upcoming_renewals(_database.async_session, days=days)


@router.get("/notifications")
async def get_notifications(
    user_type: str = Query(...),
    user_id: int = Query(...),
    category: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_async_session)
):
    stmt = select(PortalNotification).where(
        and_(
            PortalNotification.user_type == user_type.lower(),
            PortalNotification.user_id == user_id,
        )
    )
    if category and category.lower() != "all":
        stmt = stmt.where(PortalNotification.category == category.lower())

    stmt = stmt.order_by(desc(PortalNotification.id))
    res = await db.execute(stmt)
    return res.scalars().all()


@router.patch("/notifications/{notification_id}/read")
async def mark_notification_read(
    notification_id: int,
    db: AsyncSession = Depends(get_async_session)
):
    notif = await db.get(PortalNotification, notification_id)
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")
    notif.is_read = True
    await db.commit()
    return {"status": "marked_read"}


@router.post("/notifications/mark-all-read")
async def mark_all_notifications_read(
    user_type: str = Query(...),
    user_id: int = Query(...),
    db: AsyncSession = Depends(get_async_session)
):
    stmt = select(PortalNotification).where(
        and_(
            PortalNotification.user_type == user_type.lower(),
            PortalNotification.user_id == user_id,
            PortalNotification.is_read == False,
        )
    )
    res = await db.execute(stmt)
    items = res.scalars().all()
    for item in items:
        item.is_read = True
    await db.commit()
    return {"status": "all_marked_read", "count": len(items)}


# ============================================================================
# 9. CAREER / JOB OPPORTUNITIES (FOR BENEFICIARIES)
# ============================================================================

@router.get("/jobs")
async def get_jobs(db: AsyncSession = Depends(get_async_session)):
    stmt = select(PortalJob).where(PortalJob.status == "Active").order_by(desc(PortalJob.id))
    res = await db.execute(stmt)
    return res.scalars().all()


JOB_TYPES = ("Full Time", "Part Time", "Contract", "Internship", "Immediate", "Work From Home")


def _validate_job(data: JobCreate) -> dict:
    """Server-side checks for the job posting form. Returns cleaned values or raises 422."""
    errors = {}
    clean = lambda v: (v or "").strip()
    business = clean(data.business_name)
    title = clean(data.job_title)
    location = clean(data.location)
    desc_ = clean(data.description)
    qual = clean(data.qualification)
    pref = clean(data.candidate_preference)
    exp = clean(data.experience)
    salary = clean(data.salary_range)
    phone = "".join(ch for ch in clean(data.contact_phone) if ch.isdigit())
    posted = clean(data.posted_date) or datetime.utcnow().strftime("%Y-%m-%d")
    job_type = clean(data.job_type) or "Full Time"

    if len(business) < 2:
        errors["business_name"] = "Company name is required."
    if not (2 <= len(title) <= 100):
        errors["job_title"] = "Job role must be 2 to 100 characters."
    if len(desc_) < 20:
        errors["description"] = "Job description must be at least 20 characters."
    if len(qual) < 2:
        errors["qualification"] = "Qualification is required."
    if data.openings is None or not (1 <= data.openings <= 1000):
        errors["openings"] = "Number of openings must be between 1 and 1000."
    try:
        datetime.strptime(posted, "%Y-%m-%d")
    except ValueError:
        errors["posted_date"] = "Posted date must be a valid date (YYYY-MM-DD)."
    if job_type not in JOB_TYPES:
        errors["job_type"] = f"Job type must be one of: {', '.join(JOB_TYPES)}."
    if len(pref) < 2:
        errors["candidate_preference"] = "Candidate preference is required."
    if len(exp) < 1:
        errors["experience"] = "Experience is required."
    if len(salary) < 1:
        errors["salary_range"] = "Salary is required."
    if len(location) < 2:
        errors["location"] = "Location is required."
    if phone and not (len(phone) == 10 and phone[0] in "6789"):
        errors["contact_phone"] = "Contact phone must be a valid 10-digit mobile number."
    if errors:
        raise HTTPException(status_code=422, detail={"message": "Please fix the highlighted fields.", "errors": errors})
    return dict(
        business_name=business, job_title=title, job_type=job_type, location=location,
        salary_range=salary, description=desc_, contact_phone=phone or None,
        qualification=qual, openings=data.openings, posted_date=posted,
        candidate_preference=pref, experience=exp,
    )


@router.post("/jobs", status_code=status.HTTP_201_CREATED)
async def create_job(data: JobCreate, db: AsyncSession = Depends(get_async_session)):
    values = _validate_job(data)
    if data.subscriber_id:
        sub = await db.get(Subscriber, data.subscriber_id)
        if not sub or getattr(sub, "is_deleted", False):
            raise HTTPException(status_code=404, detail="Subscriber not found")
        # Company name always comes from the subscriber who posts the job.
        values["business_name"] = sub.business_name or values["business_name"]
    job = PortalJob(subscriber_id=data.subscriber_id, status="Active", **values)
    db.add(job)
    await db.commit()
    await db.refresh(job)
    return job


@router.get("/subscriber/{subscriber_id}/jobs")
async def get_subscriber_jobs(subscriber_id: int, db: AsyncSession = Depends(get_async_session)):
    """Jobs posted by one subscriber, each with the beneficiaries who applied."""
    jobs = (await db.execute(
        select(PortalJob).where(PortalJob.subscriber_id == subscriber_id).order_by(desc(PortalJob.id))
    )).scalars().all()
    job_ids = [j.id for j in jobs]
    apps = []
    if job_ids:
        apps = (await db.execute(
            select(PortalJobApplication).where(PortalJobApplication.job_id.in_(job_ids)).order_by(desc(PortalJobApplication.id))
        )).scalars().all()
    ben_ids = list({a.beneficiary_id for a in apps})
    bens = {}
    if ben_ids:
        rows = (await db.execute(select(Beneficiary).where(Beneficiary.id.in_(ben_ids)))).scalars().all()
        bens = {b.id: b for b in rows}
    by_job = {}
    for a in apps:
        b = bens.get(a.beneficiary_id)
        by_job.setdefault(a.job_id, []).append({
            "id": a.id,
            "job_id": a.job_id,
            "beneficiary_id": a.beneficiary_id,
            "beneficiary_name": a.beneficiary_name,
            "status": a.status,
            "applied_at": a.created_at,
            "phone": getattr(b, "whatsapp_number", None) if b else None,
            "email": getattr(b, "email", None) if b else None,
            "qualification": getattr(b, "qualification", None) if b else None,
            "location": getattr(b, "location", None) if b else None,
            "occupation": getattr(b, "occupation", None) if b else None,
            "resume": getattr(b, "resume", None) if b else None,
        })
    out = []
    for j in jobs:
        d = {c.name: getattr(j, c.name) for c in j.__table__.columns}
        d["applications"] = by_job.get(j.id, [])
        d["application_count"] = len(d["applications"])
        out.append(d)
    return out


@router.patch("/jobs/{job_id}/status")
async def subscriber_update_job_status(job_id: int, data: JobStatusUpdate, db: AsyncSession = Depends(get_async_session)):
    job = await db.get(PortalJob, job_id)
    if not job or job.subscriber_id != data.subscriber_id:
        raise HTTPException(status_code=404, detail="Job opening not found")
    job.status = "Closed" if data.status.strip().lower() in ("closed", "close") else "Active"
    await db.commit()
    await db.refresh(job)
    return job


@router.patch("/jobs/applications/{application_id}/status")
async def update_job_application_status(
    application_id: int, data: JobApplicationStatusUpdate, db: AsyncSession = Depends(get_async_session)
):
    allowed = {"applied": "Applied", "shortlisted": "Shortlisted", "selected": "Selected", "rejected": "Rejected"}
    new_status = allowed.get(data.status.strip().lower())
    if not new_status:
        raise HTTPException(status_code=422, detail="Status must be Applied, Shortlisted, Selected or Rejected")
    app_row = await db.get(PortalJobApplication, application_id)
    if not app_row:
        raise HTTPException(status_code=404, detail="Application not found")
    job = await db.get(PortalJob, app_row.job_id)
    if not job or job.subscriber_id != data.subscriber_id:
        raise HTTPException(status_code=404, detail="Application not found")
    app_row.status = new_status
    await db.commit()
    return {"id": app_row.id, "status": app_row.status}


@router.get("/jobs/applied")
async def get_applied_jobs(beneficiary_id: int, db: AsyncSession = Depends(get_async_session)):
    """Applications made by one beneficiary (used to show 'Applied' on job cards)."""
    rows = (await db.execute(
        select(PortalJobApplication).where(PortalJobApplication.beneficiary_id == beneficiary_id)
    )).scalars().all()
    return [{"job_id": a.job_id, "status": a.status, "applied_at": a.created_at} for a in rows]


@router.post("/jobs/{job_id}/apply", status_code=status.HTTP_201_CREATED)
async def apply_job(
    job_id: int,
    data: JobApplyCreate,
    db: AsyncSession = Depends(get_async_session)
):
    job = await db.get(PortalJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job opening not found")
    if (job.status or "Active") != "Active":
        raise HTTPException(status_code=400, detail="This job opening is closed")
    existing = (await db.execute(
        select(PortalJobApplication).where(
            and_(PortalJobApplication.job_id == job_id, PortalJobApplication.beneficiary_id == data.beneficiary_id)
        )
    )).scalars().first()
    if existing:
        return {"status": "applied", "applicationId": existing.id, "jobTitle": job.job_title, "alreadyApplied": True}

    app = PortalJobApplication(
        job_id=job_id,
        beneficiary_id=data.beneficiary_id,
        beneficiary_name=data.beneficiary_name,
        status="Applied",
    )
    db.add(app)
    await db.commit()
    await db.refresh(app)
    return {"status": "applied", "applicationId": app.id, "jobTitle": job.job_title}


# ============================================================================
# 10. CATEGORIES
# ============================================================================

@router.get("/categories")
async def get_portal_categories(db: AsyncSession = Depends(get_async_session)):
    stmt = select(Category).order_by(Category.name)
    res = await db.execute(stmt)
    cats = res.scalars().all()
    return [{"id": c.id, "name": c.name, "slug": c.slug, "icon": c.icon} for c in cats]


# ============================================================================
# 11. PROFILE MANAGEMENT (BENEFICIARY & SUBSCRIBER)
# ============================================================================

class BeneficiaryProfileUpdate(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    occupation: Optional[str] = None
    qualification: Optional[str] = None
    year_of_passing: Optional[str] = None
    address: Optional[str] = None
    resume_url: Optional[str] = None

@router.get("/beneficiaries/{beneficiary_id}/profile")
async def get_beneficiary_profile(
    beneficiary_id: int,
    db: AsyncSession = Depends(get_async_session)
):
    ben = await db.get(Beneficiary, beneficiary_id)
    if not ben or ben.is_deleted:
        raise HTTPException(status_code=404, detail="Beneficiary not found")
    return {
        "id": ben.id,
        "name": ben.beneficiary_name,
        "phone": ben.whatsapp_number,
        "email": ben.email,
        "occupation": ben.occupation or "Member",
        "qualification": ben.qualification,
        "year_of_passing": ben.year_of_passing,
        "address": ben.address,
        "resume_url": ben.resume,
        "status": ben.status,
        "jobs_taken": ben.jobs_taken or 0,
        "total_rewards_gained": ben.total_rewards_gained or 0,
        "total_business_given": ben.total_business_given or 0.0,
        "subscriber_name": ben.subscriber_name,
        "joined_date": ben.joined_date,
    }


@router.put("/beneficiaries/{beneficiary_id}/profile")
async def update_beneficiary_profile(
    beneficiary_id: int,
    data: BeneficiaryProfileUpdate,
    db: AsyncSession = Depends(get_async_session)
):
    ben = await db.get(Beneficiary, beneficiary_id)
    if not ben or ben.is_deleted:
        raise HTTPException(status_code=404, detail="Beneficiary not found")

    if data.name is not None:
        ben.beneficiary_name = data.name
    if data.phone is not None:
        ben.whatsapp_number = data.phone
    if data.email is not None:
        ben.email = data.email
    if data.occupation is not None:
        ben.occupation = data.occupation
    if data.qualification is not None:
        ben.qualification = data.qualification
    if data.year_of_passing is not None:
        ben.year_of_passing = data.year_of_passing
    if data.address is not None:
        ben.address = data.address
    if data.resume_url is not None:
        ben.resume = data.resume_url

    await db.commit()
    await db.refresh(ben)
    return {
        "status": "success",
        "message": "Profile updated successfully",
        "user": {
            "id": ben.id,
            "beneficiaryName": ben.beneficiary_name,
            "occupation": ben.occupation or "Member",
            "qualification": ben.qualification or "Graduate",
            "whatsappNumber": ben.whatsapp_number,
            "email": ben.email,
            "address": ben.address,
            "yearOfPassing": ben.year_of_passing,
            "resumeUrl": ben.resume,
            "role": "beneficiary",
        }
    }


@router.get("/subscribers/{subscriber_id}/profile")
async def get_subscriber_profile(
    subscriber_id: int,
    db: AsyncSession = Depends(get_async_session)
):
    sub = await db.get(Subscriber, subscriber_id)
    if not sub or sub.is_deleted:
        raise HTTPException(status_code=404, detail="Subscriber not found")
    return {
        "id": sub.id,
        "business_name": sub.business_name,
        "owner_name": sub.owner_name,
        "business_category": sub.business_category,
        "phone": sub.phone,
        "whatsapp_number": sub.whatsapp_number,
        "address": sub.address,
        "total_business_taken": sub.total_business_taken or 0.0,
        "total_business_given": sub.total_business_given or 0.0,
        "total_rewards_gained": sub.total_rewards_gained or 0,
        "status": sub.status,
        "joined_date": sub.joined_date,
        "email": sub.email,
        "location": sub.location,
        "logo": sub.logo,
        "business_sub_category": sub.business_sub_category,
        "established_year": sub.established_year,
        "enrollment_duration": sub.enrollment_duration,
        "renewal_date": sub.renewal_date,
    }



# ============================================================================
# 11. ADMIN OVERVIEW (read-mostly endpoints for the admin dashboard)
# ============================================================================

class AdminJobStatusUpdate(BaseModel):
    status: str  # "Active" (open) or "Closed"


def _row_to_dict(obj) -> dict:
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


@router.get("/admin/jobs")
async def admin_list_jobs(db: AsyncSession = Depends(get_async_session)):
    """All jobs (open and closed) with their application counts."""
    jobs = (await db.execute(select(PortalJob).order_by(desc(PortalJob.id)))).scalars().all()
    counts_res = await db.execute(
        select(PortalJobApplication.job_id, func.count(PortalJobApplication.id)).group_by(PortalJobApplication.job_id)
    )
    counts = {job_id: n for job_id, n in counts_res.all()}
    out = []
    for j in jobs:
        d = _row_to_dict(j)
        d["application_count"] = counts.get(j.id, 0)
        out.append(d)
    return out


@router.patch("/admin/jobs/{job_id}/status")
async def admin_update_job_status(
    job_id: int,
    data: AdminJobStatusUpdate,
    db: AsyncSession = Depends(get_async_session),
):
    job = await db.get(PortalJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job opening not found")
    new_status = "Closed" if data.status.strip().lower() in ("closed", "close") else "Active"
    job.status = new_status
    await db.commit()
    await db.refresh(job)
    return job


@router.get("/admin/rewards")
async def admin_list_rewards(db: AsyncSession = Depends(get_async_session)):
    """Every reward record and claim across all members."""
    records = (await db.execute(select(RewardRecord).order_by(desc(RewardRecord.id)))).scalars().all()
    claims = (await db.execute(select(RewardClaim).order_by(desc(RewardClaim.id)))).scalars().all()
    return {
        "records": [_row_to_dict(r) for r in records],
        "claims": [_row_to_dict(c) for c in claims],
        "induction_points": await _all_claimable_induction_points(db),
    }


@router.get("/admin/transactions")
async def admin_list_transactions(db: AsyncSession = Depends(get_async_session)):
    """Every business transaction across all members."""
    rows = (await db.execute(select(PortalTransaction).order_by(desc(PortalTransaction.id)))).scalars().all()
    return [_row_to_dict(r) for r in rows]
