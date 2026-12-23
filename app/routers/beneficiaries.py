from fastapi import APIRouter, Depends, HTTPException, Request, status, BackgroundTasks
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List, Optional

from ..database import get_async_session
from ..deps.access import member_record
from ..models.beneficiary import Beneficiary
from ..models.subscriber import Subscriber
from ..services.whatsapp import send_whatsapp_template, send_portal_welcome_whatsapp
from .portal import hash_password, DEFAULT_PORTAL_PASSWORD
from ..utils.validation import check_changed_fields, check_email, check_fields, check_phone, check_required

router = APIRouter(prefix="/beneficiaries", tags=["beneficiaries"])

class BeneficiaryCreate(BaseModel):
    beneficiary_name: str
    status: Optional[str] = "Active"
    whatsapp_number: Optional[str] = None
    location: Optional[str] = None
    address: Optional[str] = None
    total_business_given: Optional[float] = 0.0
    s_member_induction: Optional[str] = "Pending"
    b_member_induction: Optional[str] = "Pending"
    total_rewards_gained: Optional[int] = 0
    benefit_claim_status: Optional[str] = "Not Claimed"
    email: Optional[str] = None
    subscriber_name: Optional[str] = None
    subscriber_id: Optional[str] = None
    occupation: Optional[str] = None
    qualification: Optional[str] = None
    year_of_passing: Optional[str] = None
    resume: Optional[str] = None
    joined_date: Optional[str] = None
    referrer_type: Optional[str] = None
    referrer_name: Optional[str] = None
    referrer_phone: Optional[str] = None
    age: Optional[int] = None
    gender: Optional[str] = None
    jobs_taken: Optional[int] = 0

class BeneficiarySignup(BaseModel):
    beneficiary_name: str
    email: Optional[str] = None
    whatsapp_number: str
    location: Optional[str] = "Not Specified"
    address: Optional[str] = None
    occupation: Optional[str] = "Not Specified"
    qualification: Optional[str] = None
    year_of_passing: Optional[str] = None
    resume: Optional[str] = None
    joined_date: Optional[str] = None
    referrer_type: Optional[str] = None
    referrer_name: Optional[str] = None
    referrer_phone: Optional[str] = None
    age: Optional[int] = None
    gender: Optional[str] = None
    password: Optional[str] = None

def _required_phone(value, label):
    check_phone(value, label, required=True)


_BENEFICIARY_RULES = {
    "beneficiary_name": (check_required, "Beneficiary name"),
    "whatsapp_number": (_required_phone, "WhatsApp number"),
    "email": (check_email, "Email"),
    "referrer_phone": (check_phone, "Referrer phone"),
}


class BeneficiaryUpdate(BaseModel):
    beneficiary_name: Optional[str] = None
    status: Optional[str] = None
    whatsapp_number: Optional[str] = None
    location: Optional[str] = None
    address: Optional[str] = None
    total_business_given: Optional[float] = None
    s_member_induction: Optional[str] = None
    b_member_induction: Optional[str] = None
    total_rewards_gained: Optional[int] = None
    benefit_claim_status: Optional[str] = None
    email: Optional[str] = None
    subscriber_name: Optional[str] = None
    subscriber_id: Optional[str] = None
    occupation: Optional[str] = None
    qualification: Optional[str] = None
    year_of_passing: Optional[str] = None
    resume: Optional[str] = None
    joined_date: Optional[str] = None
    referrer_type: Optional[str] = None
    referrer_name: Optional[str] = None
    referrer_phone: Optional[str] = None
    age: Optional[int] = None
    gender: Optional[str] = None
    jobs_taken: Optional[int] = None

# Also served without the trailing slash: a redirect can drop the login header.
@router.get("", include_in_schema=False)
@router.get("/")
async def get_beneficiaries(db: AsyncSession = Depends(get_async_session)):
    stmt = select(Beneficiary).order_by(Beneficiary.id.desc())
    res = await db.execute(stmt)
    beneficiaries = res.scalars().all()
    return [member_record(b) for b in beneficiaries]

@router.get("/{beneficiary_id}")
async def get_beneficiary(beneficiary_id: int, db: AsyncSession = Depends(get_async_session)):
    stmt = select(Beneficiary).where(Beneficiary.id == beneficiary_id)
    res = await db.execute(stmt)
    beneficiary = res.scalars().first()
    if not beneficiary:
        raise HTTPException(status_code=404, detail="Beneficiary not found")
    return member_record(beneficiary)

@router.post("", status_code=status.HTTP_201_CREATED, include_in_schema=False)
@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_beneficiary(data: BeneficiaryCreate, background_tasks: BackgroundTasks, request: Request, db: AsyncSession = Depends(get_async_session)):
    who = request.state.principal
    if not who.is_staff:
        # A subscriber can only add someone as their own induction, and cannot set points or totals.
        sub = await db.get(Subscriber, int(who.id))
        data = data.model_copy(update={
            "subscriber_name": sub.business_name,
            "subscriber_id": f"WNG-SUB-{100 + sub.id}",
            "referrer_type": "Subscriber",
            "referrer_name": sub.owner_name,
            "referrer_phone": sub.whatsapp_number or sub.phone,
            "total_rewards_gained": 0,
            "total_business_given": 0.0,
            "jobs_taken": 0,
            "status": "Active",
            "s_member_induction": "Pending",
            "b_member_induction": "Pending",
            "benefit_claim_status": "Not Claimed",
        })
    check_fields(data.model_dump(), _BENEFICIARY_RULES)
    beneficiary = Beneficiary(
        beneficiary_name=data.beneficiary_name,
        status=data.status or "Active",
        whatsapp_number=data.whatsapp_number or "",
        location=data.address or data.location or "Not Specified",
        address=data.address or data.location or "",
        total_business_given=data.total_business_given or 0.0,
        s_member_induction=data.s_member_induction or "Pending",
        b_member_induction=data.b_member_induction or "Pending",
        total_rewards_gained=data.total_rewards_gained or 0,
        benefit_claim_status=data.benefit_claim_status or "Not Claimed",
        email=data.email or "",
        subscriber_name=data.subscriber_name or "N/A",
        subscriber_id=data.subscriber_id or "N/A",
        occupation=data.occupation or "Not Specified",
        qualification=data.qualification,
        year_of_passing=data.year_of_passing,
        resume=data.resume,
        joined_date=data.joined_date,
        referrer_type=data.referrer_type,
        referrer_name=data.referrer_name,
        referrer_phone=data.referrer_phone,
        age=data.age or 0,
        gender=data.gender or "Not Specified",
        jobs_taken=data.jobs_taken or 0,
        password_hash=hash_password(DEFAULT_PORTAL_PASSWORD),
        is_password_set=True,
    )
    db.add(beneficiary)
    await db.commit()
    target_phone = beneficiary.whatsapp_number
    if target_phone:
        login_url = f"http://localhost:3000/beneficiary/login?phone={target_phone}"
        background_tasks.add_task(
            send_portal_welcome_whatsapp,
            target_phone,
            beneficiary.beneficiary_name,
            "Beneficiary",
            login_url
        )

    return member_record(beneficiary)

@router.post("/signup", status_code=status.HTTP_201_CREATED)
async def signup_beneficiary(data: BeneficiarySignup, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_async_session)):
    check_fields(data.model_dump(), _BENEFICIARY_RULES)
    beneficiary = Beneficiary(
        beneficiary_name=data.beneficiary_name,
        status="Active",
        whatsapp_number=data.whatsapp_number,
        location=data.address or data.location or "Not Specified",
        address=data.address or data.location or "",
        total_business_given=0.0,
        s_member_induction="Pending",
        b_member_induction="Pending",
        total_rewards_gained=0,
        benefit_claim_status="Not Claimed",
        email=data.email or "",
        subscriber_name="Self Signed",
        subscriber_id="WNG-BEN-SELF",
        occupation=data.occupation or "Not Specified",
        qualification=data.qualification,
        year_of_passing=data.year_of_passing,
        resume=data.resume,
        joined_date=data.joined_date,
        referrer_type=data.referrer_type,
        referrer_name=data.referrer_name,
        referrer_phone=data.referrer_phone,
        age=data.age or 0,
        gender=data.gender or "Not Specified",
        jobs_taken=0,
        password_hash=hash_password(DEFAULT_PORTAL_PASSWORD),
        is_password_set=True,
    )
    db.add(beneficiary)
    await db.commit()
    await db.refresh(beneficiary)

    if beneficiary.whatsapp_number:
        background_tasks.add_task(send_whatsapp_template, beneficiary.whatsapp_number, "hello_world")

    return {"status": "success", "message": "Beneficiary registered successfully", "beneficiary": member_record(beneficiary)}


@router.put("/{beneficiary_id}")
async def update_beneficiary(beneficiary_id: int, data: BeneficiaryUpdate, db: AsyncSession = Depends(get_async_session)):
    stmt = select(Beneficiary).where(Beneficiary.id == beneficiary_id)
    res = await db.execute(stmt)
    beneficiary = res.scalars().first()
    if not beneficiary:
        raise HTTPException(status_code=404, detail="Beneficiary not found")

    update_data = data.model_dump(exclude_unset=True)
    check_changed_fields(update_data, beneficiary, _BENEFICIARY_RULES)
    for field, val in update_data.items():
        setattr(beneficiary, field, val)

    await db.commit()
    await db.refresh(beneficiary)
    return member_record(beneficiary)

@router.delete("/{beneficiary_id}")
async def delete_beneficiary(beneficiary_id: int, db: AsyncSession = Depends(get_async_session)):
    stmt = select(Beneficiary).where(Beneficiary.id == beneficiary_id)
    res = await db.execute(stmt)
    beneficiary = res.scalars().first()
    if not beneficiary:
        raise HTTPException(status_code=404, detail="Beneficiary not found")

    beneficiary.is_deleted = True
    beneficiary.status = "Deleted"
    await db.commit()
    await db.refresh(beneficiary)
    return {"status": "soft_deleted", "id": beneficiary_id, "beneficiary": member_record(beneficiary)}

@router.post("/{beneficiary_id}/restore")
async def restore_beneficiary(beneficiary_id: int, db: AsyncSession = Depends(get_async_session)):
    stmt = select(Beneficiary).where(Beneficiary.id == beneficiary_id)
    res = await db.execute(stmt)
    beneficiary = res.scalars().first()
    if not beneficiary:
        raise HTTPException(status_code=404, detail="Beneficiary not found")

    beneficiary.is_deleted = False
    beneficiary.status = "Active"
    await db.commit()
    await db.refresh(beneficiary)
    return {"status": "restored", "id": beneficiary_id, "beneficiary": member_record(beneficiary)}

