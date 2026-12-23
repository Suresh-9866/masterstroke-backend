"""Business Referral Given: subscriber-to-subscriber business, QR scan prefill, reward points and history."""
import asyncio
import json
import math
from datetime import date, datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_async_session
from ..models.business_referral import BusinessReferralGiven
from ..models.portal import PortalNotification, PortalTransaction
from ..models.subscriber import Subscriber
from ..services.referral_notify import send_business_referral_whatsapp
from ..services.quarter_rewards import apply_quarter_rate, india_today, new_reward_record, quarter_status
from ..services.reward_rules import business_points, get_rules, is_bulk, rate_for

router = APIRouter(prefix="/portal/business-referrals", tags=["business-referrals"])

MAX_AMOUNT = 100_000_000  # ₹10 crore, a sanity cap for typing mistakes
MAX_ATTACHMENTS = 6


def member_code(sub_id: int) -> str:
    return f"WNG-SUB-{100 + sub_id}"


def member_card(sub: Subscriber, rules: dict) -> dict:
    return {
        "id": sub.id,
        "member_code": member_code(sub.id),
        "business_name": sub.business_name,
        "owner_name": sub.owner_name,
        "category": sub.business_category,
        "sub_category": sub.business_sub_category,
        "address": sub.address or sub.location,
        "logo": sub.logo,
        # Points per ₹100 for business given to this member; null means the rate is not set yet.
        "points_per_100_inr": rate_for(rules, sub.business_category, sub.business_sub_category),
        "is_bulk": is_bulk(rules, sub.business_category, sub.business_sub_category),
    }


class BusinessReferralCreate(BaseModel):
    giver_subscriber_id: int
    receiver_subscriber_id: int
    amount: float
    description: str = Field(..., min_length=3, max_length=1000)
    transaction_date: Optional[str] = None
    attachments: List[str] = []
    source: Optional[str] = "manual"

    @field_validator("amount")
    @classmethod
    def _amount(cls, v: float) -> float:
        if v is None or not math.isfinite(v) or v <= 0:
            raise ValueError("Business amount must be greater than 0")
        if v > MAX_AMOUNT:
            raise ValueError("Business amount is too large")
        return round(v, 2)

    @field_validator("description")
    @classmethod
    def _desc(cls, v: str) -> str:
        v = (v or "").strip()
        if len(v) < 3:
            raise ValueError("Business description must be at least 3 characters")
        return v

    @field_validator("transaction_date")
    @classmethod
    def _date(cls, v: Optional[str]) -> Optional[str]:
        if not v:
            return None
        try:
            d = datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError("Date must be in YYYY-MM-DD format")
        if d.date() > (datetime.utcnow() + timedelta(days=1)).date():
            raise ValueError("Date cannot be in the future")
        return v

    @field_validator("attachments")
    @classmethod
    def _attachments(cls, v: List[str]) -> List[str]:
        v = [a.strip() for a in (v or []) if isinstance(a, str) and a.strip()]
        if len(v) > MAX_ATTACHMENTS:
            raise ValueError(f"At most {MAX_ATTACHMENTS} photos can be attached")
        for a in v:
            if len(a) > 2048 or not (a.startswith("http://") or a.startswith("https://") or a.startswith("/")):
                raise ValueError("Attachments must be uploaded file links")
        return v

    @field_validator("source")
    @classmethod
    def _source(cls, v: Optional[str]) -> str:
        return "qr" if (v or "").lower() == "qr" else "manual"


async def _active_subscriber(db: AsyncSession, sub_id: int) -> Optional[Subscriber]:
    sub = await db.get(Subscriber, sub_id)
    if not sub or sub.is_deleted:
        return None
    return sub


@router.get("/config")
async def get_config(db: AsyncSession = Depends(get_async_session)):
    rules = await get_rules(db)
    return {"points_per_100_inr": rules["points_per_100"], "rules": rules}


@router.get("/quarter")
async def get_quarter(
    subscriber_id: int = Query(...),
    day: Optional[date] = Query(None),
    db: AsyncSession = Depends(get_async_session),
):
    """Business given and the reward rate reached in the calendar quarter containing `day` (default: today)."""
    return await quarter_status(db, await get_rules(db), subscriber_id, day or india_today())


@router.get("/members")
async def list_members(
    exclude_id: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_async_session),
):
    """Existing WINGS subscriber businesses, for the Subscriber Name listbox."""
    stmt = select(Subscriber).where(Subscriber.is_deleted == False).order_by(Subscriber.business_name)  # noqa: E712
    if exclude_id is not None:
        stmt = stmt.where(Subscriber.id != exclude_id)
    subs = (await db.execute(stmt)).scalars().all()
    rules = await get_rules(db)
    return [member_card(s, rules) for s in subs if s.business_name]


@router.get("/members/{subscriber_id}")
async def get_member(subscriber_id: int, db: AsyncSession = Depends(get_async_session)):
    """Public card for one subscriber business: what a scanned QR code resolves to."""
    sub = await _active_subscriber(db, subscriber_id)
    if not sub:
        raise HTTPException(status_code=404, detail="This WINGS business was not found or is no longer active")
    return member_card(sub, await get_rules(db))


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_business_referral(data: BusinessReferralCreate, db: AsyncSession = Depends(get_async_session)):
    if data.giver_subscriber_id == data.receiver_subscriber_id:
        raise HTTPException(status_code=422, detail="You cannot give a business referral to your own business")

    giver = await _active_subscriber(db, data.giver_subscriber_id)
    if not giver:
        raise HTTPException(status_code=404, detail="Your subscriber account was not found")
    receiver = await _active_subscriber(db, data.receiver_subscriber_id)
    if not receiver:
        raise HTTPException(status_code=404, detail="The selected subscriber business was not found")

    # Entries by the same giver are saved one at a time, so each sees the full quarter total.
    await db.refresh(giver, with_for_update=True)

    tx_date = data.transaction_date or india_today().isoformat()
    rules = await get_rules(db)

    given_tx = PortalTransaction(
        user_type="subscriber",
        user_id=giver.id,
        transaction_type="GIVEN",
        business_name=giver.business_name,
        counterparty_name=receiver.business_name,
        counterparty_type="Subscriber",
        amount=data.amount,
        description=data.description,
        transaction_date=tx_date,
        status="Verified",
    )
    received_tx = PortalTransaction(
        user_type="subscriber",
        user_id=receiver.id,
        transaction_type="RECEIVED",
        business_name=receiver.business_name,
        counterparty_name=giver.business_name,
        counterparty_type="Subscriber",
        amount=data.amount,
        description=data.description,
        transaction_date=tx_date,
        status="Verified",
    )
    db.add_all([given_tx, received_tx])
    await db.flush()

    giver.total_business_given = (giver.total_business_given or 0.0) + data.amount
    receiver.total_business_taken = (receiver.total_business_taken or 0.0) + data.amount

    referral = BusinessReferralGiven(
        giver_subscriber_id=giver.id,
        giver_business_name=giver.business_name,
        giver_owner_name=giver.owner_name,
        receiver_subscriber_id=receiver.id,
        receiver_business_name=receiver.business_name,
        receiver_owner_name=receiver.owner_name,
        receiver_category=receiver.business_category,
        amount=data.amount,
        description=data.description,
        reward_points=0,
        attachments=json.dumps(data.attachments) if data.attachments else None,
        source=data.source,
        transaction_date=tx_date,
        given_transaction_id=given_tx.id,
        received_transaction_id=received_tx.id,
    )
    db.add(referral)
    await db.flush()

    quarter = None
    extra_points = 0  # added to this quarter's earlier entries when a higher rate is reached
    if is_bulk(rules, receiver.business_category, receiver.business_sub_category):
        points = business_points(data.amount, rules["bulk_points_per_100"])
        if points > 0:
            referral.reward_points = points
            db.add(new_reward_record(referral, points))
    else:
        points_so_far = select(func.coalesce(func.sum(BusinessReferralGiven.reward_points), 0)).where(
            BusinessReferralGiven.giver_subscriber_id == giver.id
        )
        before = (await db.execute(points_so_far)).scalar_one()
        quarter = await apply_quarter_rate(db, rules, giver.id, date.fromisoformat(tx_date))
        await db.flush()
        points = referral.reward_points
        extra_points = (await db.execute(points_so_far)).scalar_one() - before - points

    amount_text = f"₹{data.amount:,.0f}"
    extra_text = (
        f" Your business given in {quarter['label']} reached ₹{quarter['total']:,.0f}, so the {quarter['rate']:g}% rate "
        f"now applies to the whole quarter and {extra_points:,} more points were added for your earlier entries."
        if extra_points > 0 else ""
    )
    db.add_all([
        PortalNotification(
            user_type="subscriber",
            user_id=receiver.id,
            title="Business referral received",
            message=f"{giver.business_name} gave your business a referral worth {amount_text}: {data.description}"[:1000],
            category="business",
        ),
        PortalNotification(
            user_type="subscriber",
            user_id=giver.id,
            title="Reward points earned" if points > 0 else "Business referral recorded",
            message=(
                f"You earned {points} reward points for {amount_text} business given to {receiver.business_name}.{extra_text}"
                if points > 0
                else f"Your {amount_text} business given to {receiver.business_name} is recorded. No reward points were added."
            ),
            category="rewards",
        ),
    ])
    await db.commit()
    await db.refresh(referral)

    # WhatsApp notice to the receiving subscriber. Runs off the event loop; failure never undoes the save.
    wa_status = await asyncio.to_thread(
        send_business_referral_whatsapp,
        receiver.whatsapp_number or receiver.phone or "",
        receiver.owner_name or receiver.business_name,
        giver.business_name,
        giver.owner_name or "",
        data.amount,
        data.description,
    )
    referral.whatsapp_status = wa_status
    await db.commit()

    return {
        "id": referral.id,
        "giver_subscriber_id": giver.id,
        "receiver": member_card(receiver, rules),
        "amount": referral.amount,
        "description": referral.description,
        "reward_points": referral.reward_points,
        "extra_points": extra_points,
        "quarter": quarter,
        "attachments": data.attachments,
        "source": referral.source,
        "transaction_date": referral.transaction_date,
        "given_transaction_id": given_tx.id,
        "whatsapp_status": wa_status,
    }


@router.get("/history")
async def get_history(subscriber_id: int = Query(...), db: AsyncSession = Depends(get_async_session)):
    """Everything for Transactions & History: business given (with reward points), business received
    (no points) and member inductions (with points)."""
    sub = await _active_subscriber(db, subscriber_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Subscriber not found")

    txs = (await db.execute(
        select(PortalTransaction)
        .where(and_(PortalTransaction.user_type == "subscriber", PortalTransaction.user_id == subscriber_id))
        .order_by(desc(PortalTransaction.id))
    )).scalars().all()

    refs = (await db.execute(
        select(BusinessReferralGiven).where(BusinessReferralGiven.giver_subscriber_id == subscriber_id)
    )).scalars().all()
    ref_by_tx = {r.given_transaction_id: r for r in refs if r.given_transaction_id}

    received_refs = (await db.execute(
        select(BusinessReferralGiven).where(BusinessReferralGiven.receiver_subscriber_id == subscriber_id)
    )).scalars().all()
    rref_by_tx = {r.received_transaction_id: r for r in received_refs if r.received_transaction_id}

    rules = await get_rules(db)
    items = []
    for t in txs:
        kind = (t.transaction_type or "").upper()
        if kind == "GIVEN":
            r = ref_by_tx.get(t.id)
            pts = r.reward_points if r else business_points(t.amount, rules["points_per_100"])
            owner = r.receiver_owner_name if r else None
        else:
            r = rref_by_tx.get(t.id)
            pts = None  # business received earns no reward points
            owner = r.giver_owner_name if r else None
        attachments = []
        if r and r.attachments:
            try:
                attachments = json.loads(r.attachments)
            except Exception:
                attachments = []
        items.append({
            "id": t.id,
            "kind": kind,
            "business_name": t.counterparty_name,
            "owner_name": owner,
            "counterparty_type": t.counterparty_type or "Subscriber",
            "amount": t.amount or 0,
            "description": t.description,
            "date": t.transaction_date,
            "status": t.status,
            "reward_points": pts,
            "attachments": attachments,
            "source": r.source if r else None,
        })

    # Inductions reuse the existing Referrals logic so both screens always agree.
    from .portal import _plan_points, get_inductions
    try:
        inductions = await get_inductions(user_type="subscriber", user_id=subscriber_id, filter_type="ALL", db=db)
    except HTTPException:
        inductions = []

    given = [i for i in items if i["kind"] == "GIVEN"]
    received = [i for i in items if i["kind"] == "RECEIVED"]
    given_points = sum(i["reward_points"] or 0 for i in given)
    plan_points = _plan_points(rules, sub)
    induction_points = sum(i["rewardPoints"] or 0 for i in inductions)

    return {
        "points_per_100_inr": rules["points_per_100"],
        "summary": {
            "total_given": sum(i["amount"] for i in given),
            "total_received": sum(i["amount"] for i in received),
            "given_count": len(given),
            "received_count": len(received),
            "induction_count": len(inductions),
            "subscriber_inductions": sum(1 for i in inductions if i.get("type") == "Subscriber"),
            "beneficiary_inductions": sum(1 for i in inductions if i.get("type") == "Beneficiary"),
            "given_points": given_points,
            "induction_points": induction_points,
            "plan_points": plan_points,
            "total_points": given_points + induction_points + plan_points,
        },
        "items": items,
        "inductions": inductions,
    }
