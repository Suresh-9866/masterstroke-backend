import re

from fastapi import APIRouter, Depends, HTTPException, Request, status, BackgroundTasks
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List, Optional

from ..database import get_async_session
from ..deps.access import member_record, subscriber_view
from ..models.subscriber import Subscriber
from ..services.whatsapp import send_whatsapp_template, send_portal_welcome_whatsapp
from .portal import hash_password, DEFAULT_PORTAL_PASSWORD
from ..services.renewal_plans import PLAN_LABELS, allowed_renewals, plan_years, renewal_summary
from ..services.renewal_reminders import _add_years, renewal_date_for
from ..utils.validation import (
    check_changed_fields, check_fields, check_gst, check_non_negative,
    check_phone, check_required, check_website_or_email, fail,
)


router = APIRouter(prefix="/subscribers", tags=["subscribers"])

class SubscriberCreate(BaseModel):
    business_name: str
    business_category: str
    owner_name: str
    total_business_taken: Optional[float] = 0.0
    total_business_given: Optional[float] = 0.0
    business_count: Optional[int] = 0
    leads: Optional[int] = 0
    s_member_induction: Optional[str] = "Pending"
    b_member_induction: Optional[str] = "Pending"
    total_rewards_gained: Optional[int] = 0
    benefit_claim_status: Optional[str] = "Not Claimed"
    phone: Optional[str] = None
    email: Optional[str] = None
    location: Optional[str] = None
    joined_date: Optional[str] = None
    business_sub_category: Optional[str] = None
    established_year: Optional[str] = None
    gender: Optional[str] = None
    address: Optional[str] = None
    whatsapp_number: Optional[str] = None
    gst_number: Optional[str] = None
    about_business: Optional[str] = None
    target_customers: Optional[str] = None
    enrollment_duration: Optional[str] = None
    renewal_date: Optional[str] = None
    referrer_type: Optional[str] = None
    referrer_name: Optional[str] = None
    referrer_phone: Optional[str] = None
    ad_image: Optional[str] = None
    ad_description: Optional[str] = None
    ad_start_date: Optional[str] = None
    ad_end_date: Optional[str] = None
    logo: Optional[str] = None
    number_of_renewals: Optional[int] = 0

_SUBSCRIBER_RULES = {
    "business_name": (check_required, "Business name"),
    "owner_name": (check_required, "Owner name"),
    "phone": (check_phone, "Contact number"),
    "whatsapp_number": (check_phone, "WhatsApp number"),
    "referrer_phone": (check_phone, "Referrer phone"),
    "email": (check_website_or_email, "Website / email"),
    "gst_number": (check_gst, "GST number"),
    "total_business_taken": (check_non_negative, "Total business taken"),
    "total_business_given": (check_non_negative, "Total business given"),
}


def _name_key(value: Optional[str]) -> str:
    return " ".join((value or "").split()).casefold()


def _phone_key(value: Optional[str]) -> str:
    """Last 10 digits, so +91 98765 43210 and 9876543210 count as the same number."""
    return re.sub(r"\D", "", value or "")[-10:]


async def _check_duplicate(
    db: AsyncSession, business_name: Optional[str], phone: Optional[str], exclude_id: Optional[int] = None
) -> None:
    """Reject a second active subscriber with the same business name and phone number."""
    name, number = _name_key(business_name), _phone_key(phone)
    if not name or not number:
        return
    rows = (await db.execute(
        select(Subscriber.id, Subscriber.business_name, Subscriber.phone).where(Subscriber.is_deleted == False)  # noqa: E712
    )).all()
    for row in rows:
        if row.id != exclude_id and _name_key(row.business_name) == name and _phone_key(row.phone) == number:
            fail("Duplicate subscriber", f'"{row.business_name}" is already registered with this phone number')


def _check_renewal_count(count: Optional[int], enrollment_duration: Optional[str]) -> None:
    """Completed renewals must stay between 0 and what the subscriber's plan allows."""
    count = count or 0
    if count < 0:
        fail("Number of renewals", "cannot be negative")
    allowed = allowed_renewals(enrollment_duration)
    if count > allowed:
        plan = PLAN_LABELS.get(plan_years(enrollment_duration), enrollment_duration or "this plan")
        fail("Number of renewals", f"{plan} allows only {allowed} renewal{'s' if allowed != 1 else ''}")


class SubscriberUpdate(BaseModel):
    business_name: Optional[str] = None
    business_category: Optional[str] = None
    owner_name: Optional[str] = None
    total_business_taken: Optional[float] = None
    total_business_given: Optional[float] = None
    business_count: Optional[int] = None
    leads: Optional[int] = None
    s_member_induction: Optional[str] = None
    b_member_induction: Optional[str] = None
    total_rewards_gained: Optional[int] = None
    benefit_claim_status: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    location: Optional[str] = None
    joined_date: Optional[str] = None
    business_sub_category: Optional[str] = None
    established_year: Optional[str] = None
    gender: Optional[str] = None
    address: Optional[str] = None
    whatsapp_number: Optional[str] = None
    gst_number: Optional[str] = None
    about_business: Optional[str] = None
    target_customers: Optional[str] = None
    enrollment_duration: Optional[str] = None
    renewal_date: Optional[str] = None
    referrer_type: Optional[str] = None
    referrer_name: Optional[str] = None
    referrer_phone: Optional[str] = None
    ad_image: Optional[str] = None
    ad_description: Optional[str] = None
    ad_start_date: Optional[str] = None
    ad_end_date: Optional[str] = None
    logo: Optional[str] = None
    number_of_renewals: Optional[int] = None

# Also served without the trailing slash: a redirect can drop the login header.
@router.get("", include_in_schema=False)
@router.get("/")
async def get_subscribers(request: Request, db: AsyncSession = Depends(get_async_session)):
    who = request.state.principal
    stmt = select(Subscriber).order_by(Subscriber.id.desc())
    if not who.is_staff:
        stmt = stmt.where(Subscriber.is_deleted == False)  # noqa: E712
    res = await db.execute(stmt)
    subscribers = res.scalars().all()
    return [subscriber_view(who, s) for s in subscribers]

@router.get("/{subscriber_id}")
async def get_subscriber(subscriber_id: int, db: AsyncSession = Depends(get_async_session)):
    stmt = select(Subscriber).where(Subscriber.id == subscriber_id)
    res = await db.execute(stmt)
    subscriber = res.scalars().first()
    if not subscriber:
        raise HTTPException(status_code=404, detail="Subscriber not found")
    return member_record(subscriber)

@router.post("", status_code=status.HTTP_201_CREATED, include_in_schema=False)
@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_subscriber(data: SubscriberCreate, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_async_session)):
    check_fields(data.model_dump(), _SUBSCRIBER_RULES)
    _check_renewal_count(data.number_of_renewals, data.enrollment_duration)
    await _check_duplicate(db, data.business_name, data.phone)
    subscriber = Subscriber(
        business_name=data.business_name,
        business_category=data.business_category,
        owner_name=data.owner_name,
        total_business_taken=data.total_business_taken or 0.0,
        total_business_given=data.total_business_given or 0.0,
        business_count=data.business_count or 0,
        leads=data.leads or 0,
        s_member_induction=data.s_member_induction or "Pending",
        b_member_induction=data.b_member_induction or "Pending",
        total_rewards_gained=data.total_rewards_gained or 0,
        benefit_claim_status=data.benefit_claim_status or "Not Claimed",
        phone=data.phone,
        email=data.email,
        location=data.location,
        joined_date=data.joined_date,
        business_sub_category=data.business_sub_category,
        established_year=data.established_year,
        gender=data.gender,
        address=data.address,
        whatsapp_number=data.whatsapp_number,
        gst_number=data.gst_number,
        about_business=data.about_business,
        target_customers=data.target_customers,
        enrollment_duration=data.enrollment_duration,
        renewal_date=data.renewal_date,
        referrer_type=data.referrer_type,
        referrer_name=data.referrer_name,
        referrer_phone=data.referrer_phone,
        ad_image=data.ad_image,
        ad_description=data.ad_description,
        ad_start_date=data.ad_start_date,
        ad_end_date=data.ad_end_date,
        logo=data.logo,
        number_of_renewals=data.number_of_renewals if data.number_of_renewals is not None else 0,
        password_hash=hash_password(DEFAULT_PORTAL_PASSWORD),
        is_password_set=True,
    )
    db.add(subscriber)
    await db.commit()
    await db.refresh(subscriber)

    target_phone = subscriber.whatsapp_number or subscriber.phone
    if target_phone:
        login_url = f"http://localhost:3000/subscriber/login?phone={target_phone}"
        background_tasks.add_task(
            send_portal_welcome_whatsapp,
            target_phone,
            subscriber.owner_name or subscriber.business_name,
            "Subscriber",
            login_url
        )

    return member_record(subscriber)


@router.put("/{subscriber_id}")
async def update_subscriber(subscriber_id: int, data: SubscriberUpdate, db: AsyncSession = Depends(get_async_session)):
    stmt = select(Subscriber).where(Subscriber.id == subscriber_id)
    res = await db.execute(stmt)
    subscriber = res.scalars().first()
    if not subscriber:
        raise HTTPException(status_code=404, detail="Subscriber not found")

    update_data = data.model_dump(exclude_unset=True)
    check_changed_fields(update_data, subscriber, _SUBSCRIBER_RULES)
    new_name = update_data.get("business_name", subscriber.business_name)
    new_phone = update_data.get("phone", subscriber.phone)
    if (_name_key(new_name), _phone_key(new_phone)) != (_name_key(subscriber.business_name), _phone_key(subscriber.phone)):
        await _check_duplicate(db, new_name, new_phone, exclude_id=subscriber_id)
    # Only re-check the renewal count when it or the plan changes, so full-record
    # saves of older records are not blocked by a count that was already stored.
    if "number_of_renewals" in update_data or "enrollment_duration" in update_data:
        new_count = update_data.get("number_of_renewals", subscriber.number_of_renewals)
        new_plan = update_data.get("enrollment_duration", subscriber.enrollment_duration)
        if (new_count or 0) != (subscriber.number_of_renewals or 0) or (new_plan or "") != (subscriber.enrollment_duration or ""):
            _check_renewal_count(new_count, new_plan)
    for field, val in update_data.items():
        setattr(subscriber, field, val)

    await db.commit()
    await db.refresh(subscriber)
    return member_record(subscriber)

@router.get("/{subscriber_id}/renewals")
async def get_subscriber_renewals(subscriber_id: int, db: AsyncSession = Depends(get_async_session)):
    """Plan, allowed renewals, completed renewals and renewals left for one subscriber."""
    subscriber = await db.get(Subscriber, subscriber_id)
    if not subscriber:
        raise HTTPException(status_code=404, detail="Subscriber not found")
    renew_on = renewal_date_for(subscriber)
    return {"id": subscriber.id, "renewal_date": renew_on.isoformat() if renew_on else None, **renewal_summary(subscriber)}


@router.post("/{subscriber_id}/renew")
async def renew_subscriber(subscriber_id: int, db: AsyncSession = Depends(get_async_session)):
    """Record one completed renewal.

    Moves the renewal date forward by the plan length (1, 2, 3 or 5 years) and adds one to
    the completed renewals count. Refused once the plan's allowed renewals are used up.
    """
    subscriber = await db.get(Subscriber, subscriber_id)
    if not subscriber or subscriber.is_deleted:
        raise HTTPException(status_code=404, detail="Subscriber not found")

    summary = renewal_summary(subscriber)
    if not summary["can_renew"]:
        fail(
            "Renewal limit reached",
            f"{summary['plan_name']} allows {summary['allowed_renewals']} renewal"
            f"{'s' if summary['allowed_renewals'] != 1 else ''} and all have been used",
        )

    current = renewal_date_for(subscriber)
    if current:
        subscriber.renewal_date = _add_years(current, summary["plan_years"]).isoformat()
    subscriber.number_of_renewals = summary["completed_renewals"] + 1
    await db.commit()
    await db.refresh(subscriber)
    return {"subscriber": member_record(subscriber), "renewals": renewal_summary(subscriber)}


@router.delete("/{subscriber_id}")
async def delete_subscriber(subscriber_id: int, db: AsyncSession = Depends(get_async_session)):
    stmt = select(Subscriber).where(Subscriber.id == subscriber_id)
    res = await db.execute(stmt)
    subscriber = res.scalars().first()
    if not subscriber:
        raise HTTPException(status_code=404, detail="Subscriber not found")

    subscriber.is_deleted = True
    await db.commit()
    await db.refresh(subscriber)
    return {"status": "soft_deleted", "id": subscriber_id, "subscriber": member_record(subscriber)}

@router.post("/{subscriber_id}/restore")
async def restore_subscriber(subscriber_id: int, db: AsyncSession = Depends(get_async_session)):
    stmt = select(Subscriber).where(Subscriber.id == subscriber_id)
    res = await db.execute(stmt)
    subscriber = res.scalars().first()
    if not subscriber:
        raise HTTPException(status_code=404, detail="Subscriber not found")

    await _check_duplicate(db, subscriber.business_name, subscriber.phone, exclude_id=subscriber_id)
    subscriber.is_deleted = False
    await db.commit()
    await db.refresh(subscriber)
    return {"status": "restored", "id": subscriber_id, "subscriber": member_record(subscriber)}

