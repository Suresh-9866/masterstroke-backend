import json
from datetime import date, datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_async_session
from ..deps.auth import require_role
from ..models.user_profile import UserProfile
from ..models.audit_log import AuditLog
from ..services import keycloak_admin
from ..services.audit import log_audit
from ..services.app_settings import get_setting, save_setting
from ..services.reward_rules import get_rules, save_rules

router = APIRouter(prefix="/admin", tags=["admin"])

class UserOut(BaseModel):
    id: str
    keycloak_sub: str
    role: str
    full_name: Optional[str] = None
    email: Optional[str] = None
    phone_number: Optional[str] = None
    status: str
    created_at: datetime
    updated_at: datetime
    deleted_at: Optional[datetime] = None
    deleted_by: Optional[str] = None
    deleted_reason: Optional[str] = None

    class Config:
        from_attributes = True

class DeleteUserIn(BaseModel):
    reason: str

class AuditLogOut(BaseModel):
    id: str
    actor_sub: str
    actor_role: Optional[str] = None
    action: str
    target_type: Optional[str] = None
    target_id: Optional[str] = None
    extra_data: Optional[dict] = None
    created_at: datetime

    class Config:
        from_attributes = True

@router.get("/users", response_model=list[UserOut])
async def list_users(
    page: int = 1,
    page_size: int = 20,
    search: Optional[str] = None,
    role: Optional[str] = None,
    db: AsyncSession = Depends(get_async_session),
    payload: dict = Depends(require_role("admin")),
):
    if page_size > 100:
        page_size = 100
    stmt = select(UserProfile).where(UserProfile.status != "deleted")
    if role:
        stmt = stmt.where(UserProfile.role == role)
    if search:
        stmt = stmt.where(
            or_(
                UserProfile.phone_number.ilike(f"%{search}%"),
                UserProfile.email.ilike(f"%{search}%"),
                UserProfile.full_name.ilike(f"%{search}%"),
            )
        )
    stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(stmt)
    return result.scalars().all()

@router.patch("/users/{id}/suspend")
async def suspend_user(id: str, payload: dict = Depends(require_role("admin")), db: AsyncSession = Depends(get_async_session)):
    stmt = select(UserProfile).where(UserProfile.id == id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    user.status = "suspended"
    await db.commit()
    await keycloak_admin.set_user_enabled(user.keycloak_sub, False)
    await log_audit(
        db,
        payload.get("sub"),
        ",".join(payload.get("realm_access", {}).get("roles", [])),
        "SUSPEND_USER",
        "user_profile",
        str(user.id),
        None,
    )
    return {"status": "suspended"}

@router.delete("/users/{id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(id: str, body: DeleteUserIn, payload: dict = Depends(require_role("admin")), db: AsyncSession = Depends(get_async_session)):
    stmt = select(UserProfile).where(UserProfile.id == id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    user.status = "deleted"
    user.deleted_at = datetime.utcnow()
    user.deleted_by = payload.get("sub")
    user.deleted_reason = body.reason
    await db.commit()
    await keycloak_admin.set_user_enabled(user.keycloak_sub, False)
    await log_audit(
        db,
        payload.get("sub"),
        ",".join(payload.get("realm_access", {}).get("roles", [])),
        "DELETE_USER",
        "user_profile",
        str(user.id),
        {"reason": body.reason},
    )
    return

@router.get("/users/deleted", response_model=list[UserOut])
async def deleted_users(page: int = 1, page_size: int = 20, payload: dict = Depends(require_role("admin")), db: AsyncSession = Depends(get_async_session)):
    if page_size > 100:
        page_size = 100
    stmt = select(UserProfile).where(UserProfile.status == "deleted").offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(stmt)
    return result.scalars().all()

@router.post("/users/{id}/restore")
async def restore_user(id: str, payload: dict = Depends(require_role("admin")), db: AsyncSession = Depends(get_async_session)):
    stmt = select(UserProfile).where(UserProfile.id == id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    user.status = "active"
    user.deleted_at = None
    user.deleted_by = None
    user.deleted_reason = None
    await db.commit()
    await keycloak_admin.set_user_enabled(user.keycloak_sub, True)
    await log_audit(
        db,
        payload.get("sub"),
        ",".join(payload.get("realm_access", {}).get("roles", [])),
        "RESTORE_USER",
        "user_profile",
        str(user.id),
        None,
    )
    return {"status": "restored"}

@router.get("/audit-logs", response_model=list[AuditLogOut])
async def audit_logs(
    page: int = 1,
    page_size: int = 20,
    actor_sub: Optional[str] = None,
    action: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    payload: dict = Depends(require_role("admin")),
    db: AsyncSession = Depends(get_async_session),
):
    if page_size > 100:
        page_size = 100
    stmt = select(AuditLog)
    if actor_sub:
        stmt = stmt.where(AuditLog.actor_sub == actor_sub)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if date_from:
        stmt = stmt.where(AuditLog.created_at >= date_from)
    if date_to:
        stmt = stmt.where(AuditLog.created_at <= date_to)
    stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(stmt)
    return result.scalars().all()


DEFAULT_HERO_BANNER = "/images/ad1.jpg"
HERO_BANNER_KEY = "hero_banner_url"

class HeroBannerUpdate(BaseModel):
    hero_banner_url: str

@router.get("/hero-banner")
async def get_hero_banner(db: AsyncSession = Depends(get_async_session)):
    saved = await get_setting(db, HERO_BANNER_KEY)
    return {"hero_banner_url": saved or DEFAULT_HERO_BANNER}

@router.post("/hero-banner")
async def update_hero_banner(body: HeroBannerUpdate, db: AsyncSession = Depends(get_async_session)):
    url = body.hero_banner_url.strip() or DEFAULT_HERO_BANNER
    await save_setting(db, HERO_BANNER_KEY, url)
    return {"hero_banner_url": url, "message": "Hero banner updated successfully"}


# Image shown on the logout screen. Empty means "use the built-in artwork".
LOGOUT_IMAGE_KEY = "logout_image_url"

class LogoutImageUpdate(BaseModel):
    logout_image_url: str = ""

@router.get("/logout-image")
async def get_logout_image(db: AsyncSession = Depends(get_async_session)):
    saved = await get_setting(db, LOGOUT_IMAGE_KEY)
    return {"logout_image_url": saved or ""}

@router.post("/logout-image")
async def update_logout_image(body: LogoutImageUpdate, db: AsyncSession = Depends(get_async_session)):
    url = (body.logout_image_url or "").strip()
    await save_setting(db, LOGOUT_IMAGE_KEY, url)
    return {"logout_image_url": url, "message": "Logout screen image updated successfully"}

# Image slider shown in "Deals & Offers" on the subscriber dashboard.
# Stored as a JSON list of {url, title, link}; empty means "no deals yet".
DEALS_OFFERS_KEY = "deals_offers_slides"
MAX_DEALS_SLIDES = 10

class DealSlide(BaseModel):
    url: str
    title: Optional[str] = ""
    link: Optional[str] = ""

class DealsOffersUpdate(BaseModel):
    slides: list[DealSlide] = []

def _clean_slides(raw) -> list[dict]:
    out = []
    for s in raw or []:
        if not isinstance(s, dict):
            continue
        url = str(s.get("url") or "").strip()
        if not url:
            continue
        out.append({
            "url": url,
            "title": str(s.get("title") or "").strip(),
            "link": str(s.get("link") or "").strip(),
        })
    return out[:MAX_DEALS_SLIDES]

@router.get("/deals-offers")
async def get_deals_offers(db: AsyncSession = Depends(get_async_session)):
    saved = await get_setting(db, DEALS_OFFERS_KEY)
    try:
        slides = _clean_slides(json.loads(saved)) if saved else []
    except (ValueError, TypeError):
        slides = []
    return {"slides": slides}

@router.post("/deals-offers")
async def update_deals_offers(body: DealsOffersUpdate, db: AsyncSession = Depends(get_async_session)):
    slides = _clean_slides([s.model_dump() if hasattr(s, "model_dump") else s.dict() for s in body.slides])
    await save_setting(db, DEALS_OFFERS_KEY, json.dumps(slides))
    return {"slides": slides, "message": "Deals & Offers slider updated successfully"}


# Advertisements on the beneficiary dashboard. Stored as a JSON list of
# {url, title, link, placement}; placement is "header" (below the welcome
# header), "jobs" (after every 2 job cards) or "both". Empty means "no ads".
BENEFICIARY_ADS_KEY = "beneficiary_ads"
MAX_BENEFICIARY_ADS = 10
AD_PLACEMENTS = {"header", "jobs", "both"}

class BeneficiaryAd(BaseModel):
    url: str
    title: Optional[str] = ""
    link: Optional[str] = ""
    placement: Optional[str] = "both"

class BeneficiaryAdsUpdate(BaseModel):
    ads: list[BeneficiaryAd] = []

def _clean_ads(raw) -> list[dict]:
    out = []
    for a in raw or []:
        if not isinstance(a, dict):
            continue
        url = str(a.get("url") or "").strip()
        if not url:
            continue
        placement = str(a.get("placement") or "both").strip().lower()
        out.append({
            "url": url,
            "title": str(a.get("title") or "").strip(),
            "link": str(a.get("link") or "").strip(),
            "placement": placement if placement in AD_PLACEMENTS else "both",
        })
    return out[:MAX_BENEFICIARY_ADS]

@router.get("/beneficiary-ads")
async def get_beneficiary_ads(db: AsyncSession = Depends(get_async_session)):
    saved = await get_setting(db, BENEFICIARY_ADS_KEY)
    try:
        ads = _clean_ads(json.loads(saved)) if saved else []
    except (ValueError, TypeError):
        ads = []
    return {"ads": ads}

@router.post("/beneficiary-ads")
async def update_beneficiary_ads(body: BeneficiaryAdsUpdate, db: AsyncSession = Depends(get_async_session)):
    ads = _clean_ads([a.model_dump() if hasattr(a, "model_dump") else a.dict() for a in body.ads])
    await save_setting(db, BENEFICIARY_ADS_KEY, json.dumps(ads))
    return {"ads": ads, "message": "Beneficiary ads updated successfully"}


# Reward point values, edited on the admin Rewards page. A blank (null) value means "not decided yet".
Points = Optional[int]

class QuarterTier(BaseModel):
    from_amount: float = Field(..., gt=0, le=100_000_000)
    points_per_100: float = Field(..., ge=0, le=100)

class RewardRulesUpdate(BaseModel):
    subscriber_induction: dict[str, Optional[int]]
    subscriber_induction_extra_year: Points = Field(None, ge=0, le=1_000_000)
    beneficiary_student_job_seeker: Points = Field(None, ge=0, le=1_000_000)
    beneficiary_other: Points = Field(None, ge=0, le=1_000_000)
    points_per_100: Optional[float] = Field(None, ge=0, le=100)
    bulk_points_per_100: Optional[float] = Field(None, ge=0, le=100)
    bulk_categories: list[str] = []
    induction_claimable_from: Optional[date] = None
    # Left out by older versions of the admin page: the saved values are then kept.
    quarter_tiers: Optional[list[QuarterTier]] = Field(None, max_length=10)
    claim_min_points: Optional[int] = Field(None, ge=1, le=10_000_000)

@router.get("/reward-rules")
async def get_reward_rules(db: AsyncSession = Depends(get_async_session)):
    return await get_rules(db)

@router.post("/reward-rules")
async def update_reward_rules(body: RewardRulesUpdate, db: AsyncSession = Depends(get_async_session)):
    for years, points in body.subscriber_induction.items():
        if not years.isdigit() or (points is not None and not 0 <= points <= 1_000_000):
            raise HTTPException(status_code=422, detail="Subscriber induction points must be between 0 and 10,00,000")
    rules = body.model_dump(mode="json")
    rules["bulk_categories"] = [c.strip() for c in body.bulk_categories if c.strip()][:50]
    current = await get_rules(db)
    for key in ("quarter_tiers", "claim_min_points", "subscriber_induction_extra_year"):
        if rules[key] is None:
            rules[key] = current[key]
    rules["quarter_tiers"].sort(key=lambda t: t["from_amount"])
    await save_rules(db, rules)
    return rules
