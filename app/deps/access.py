"""Login check for every API route.

`guard` runs before every request (see main.py). A route that is not listed below is for admin
staff only, so a new route stays closed until someone opens it here on purpose.
"""
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, Request
from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..database import get_async_session
from ..models.beneficiary import Beneficiary
from ..models.subscriber import Subscriber
from ..models.user_profile import UserProfile

STAFF_ROLES = ("admin", "employee")
# The built-in admin login in auth.py has no user_profile row.
BUILT_IN_ADMIN = "built-in-admin"

_TOKEN_LIFE = {"staff": timedelta(days=7), "subscriber": timedelta(days=30), "beneficiary": timedelta(days=30)}


def _signing_key() -> str:
    """AUTH_SECRET when set; otherwise derived from the database URL, so no server set-up is needed."""
    secret = os.getenv("AUTH_SECRET") or f"wings-login|{Settings().DATABASE_URL}"
    return hashlib.sha256(secret.encode()).hexdigest()


_KEY = _signing_key()


def issue_token(kind: str, account_id) -> str:
    """Signed login token. `kind` is "staff", "subscriber" or "beneficiary"."""
    now = datetime.now(timezone.utc)
    return jwt.encode({"sub": str(account_id), "kind": kind, "iat": now, "exp": now + _TOKEN_LIFE[kind]}, _KEY, algorithm="HS256")


class Principal:
    """Who is making the request. `role` is admin, employee, subscriber or beneficiary."""

    def __init__(self, role: str, account_id: str):
        self.role = role
        self.id = account_id

    @property
    def is_staff(self) -> bool:
        return self.role in STAFF_ROLES

    def owns(self, user_type, user_id) -> bool:
        return self.role == str(user_type or "").lower() and self.id == str(user_id)


async def _read_principal(request: Request, db: AsyncSession) -> Optional[Principal]:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        claims = jwt.decode(token, _KEY, algorithms=["HS256"], options={"require": ["exp", "sub"]})
    except jwt.PyJWTError:
        return None
    kind, account_id = claims.get("kind"), claims["sub"]

    # Checked on every request, so a removed member or employee loses access at once.
    if kind == "staff":
        if account_id == BUILT_IN_ADMIN:
            return Principal("admin", account_id)
        row = (await db.execute(select(UserProfile.role, UserProfile.status).where(
            cast(UserProfile.id, String).in_([account_id, account_id.replace("-", "")])
        ))).first()
        if row and row.role in STAFF_ROLES and (row.status or "active") == "active":
            return Principal(row.role, account_id)
    elif kind in ("subscriber", "beneficiary"):
        model = Subscriber if kind == "subscriber" else Beneficiary
        found = (await db.execute(select(model.id).where(model.id == int(account_id), model.is_deleted == False))).first()  # noqa: E712
        if found:
            return Principal(kind, account_id)
    return None


# ---------------------------------------------------------------------------
# Who may use which route
# ---------------------------------------------------------------------------

# No login needed: signing in, signing up, and content shown before login.
PUBLIC = {
    ("GET", "/health"), ("GET", "/ready"),
    ("POST", "/auth/login"), ("POST", "/auth/logout"),
    ("POST", "/auth/forgot-password/request"), ("POST", "/auth/forgot-password/verify-otp"), ("POST", "/auth/forgot-password/reset"),
    ("POST", "/portal/auth/request-otp"), ("POST", "/portal/auth/verify-otp"), ("POST", "/portal/auth/login-credentials"),
    ("POST", "/portal/auth/forgot-password/request"), ("POST", "/portal/auth/forgot-password/verify"),
    ("POST", "/portal/auth/forgot-password/reset"),
    ("POST", "/beneficiaries/signup"), ("POST", "/upload/"),
    ("GET", "/admin/hero-banner"), ("GET", "/admin/logout-image"), ("GET", "/admin/deals-offers"), ("GET", "/admin/beneficiary-ads"),
    ("GET", "/portal/categories"), ("GET", "/categories"), ("GET", "/businesses"),
}

# These use the older Keycloak login and check it themselves.
KEYCLOAK = {
    ("POST", "/auth/register"), ("POST", "/auth/refresh"), ("GET", "/auth/me"), ("GET", "/auth/test-role/{role}"),
    ("POST", "/otp-stub/request"), ("POST", "/otp-stub/verify"),
    ("GET", "/admin/users"), ("PATCH", "/admin/users/{id}/suspend"), ("DELETE", "/admin/users/{id}"),
    ("GET", "/admin/users/deleted"), ("POST", "/admin/users/{id}/restore"), ("GET", "/admin/audit-logs"),
    ("POST", "/categories"), ("DELETE", "/categories/{id}"),
    ("POST", "/businesses"), ("PATCH", "/businesses/{id}"), ("GET", "/businesses/{id}"),
    ("PATCH", "/businesses/{id}/approve"), ("PATCH", "/businesses/{id}/reject"),
    ("POST", "/businesses/{id}/media"), ("DELETE", "/businesses/{id}/media/{media_id}"),
    ("POST", "/receipts"), ("PATCH", "/receipts/{id}/approve"), ("PATCH", "/receipts/{id}/reject"),
    ("GET", "/rewards/me"), ("GET", "/rewards/summary"), ("POST", "/referrals"), ("GET", "/referrals/me"),
}

# Any logged-in member. These carry no points except where the route itself limits them to their owner.
ANY_MEMBER = {
    ("GET", "/portal/jobs"), ("GET", "/portal/offers"),
    ("GET", "/portal/business-referrals/config"), ("GET", "/portal/business-referrals/members"),
    ("GET", "/portal/business-referrals/members/{subscriber_id}"),
    ("GET", "/portal/subscribers/{subscriber_id}/profile-catalog"), ("GET", "/portal/subscribers/{subscriber_id}/gallery"),
    ("PATCH", "/portal/notifications/{notification_id}/read"),
}

# Any logged-in subscriber.
ANY_SUBSCRIBER = {
    ("GET", "/subscribers"), ("GET", "/subscribers/"),
    ("POST", "/beneficiaries"), ("POST", "/beneficiaries/"),
}

# Only the admin role, not employees.
ADMIN_ONLY = {
    ("POST", "/employees/"), ("PUT", "/employees/{employee_id}"),
    ("DELETE", "/employees/{employee_id}"), ("POST", "/employees/{employee_id}/restore"),
}

# Only the member the data belongs to: where the request names them, as (place, member type, id field).
# A member type starting with "=" is fixed; otherwise it is the field that holds it.
OWNER = {
    ("POST", "/portal/auth/set-password"): ("body", "user_type", "user_id"),
    ("GET", "/portal/dashboard-summary"): ("query", "user_type", "user_id"),
    ("GET", "/portal/transactions"): ("query", "user_type", "user_id"),
    ("POST", "/portal/transactions"): ("body", "user_type", "user_id"),
    ("GET", "/portal/rewards"): ("query", "user_type", "user_id"),
    ("POST", "/portal/rewards/claim"): ("body", "user_type", "user_id"),
    ("GET", "/portal/inductions"): ("query", "user_type", "user_id"),
    ("GET", "/portal/referrals"): ("query", "user_type", "user_id"),
    ("POST", "/portal/referrals"): ("body", "referrer_type", "referrer_id"),
    ("GET", "/portal/notifications"): ("query", "user_type", "user_id"),
    ("POST", "/portal/notifications/mark-all-read"): ("query", "user_type", "user_id"),
    ("GET", "/portal/business-referrals/quarter"): ("query", "=subscriber", "subscriber_id"),
    ("GET", "/portal/business-referrals/history"): ("query", "=subscriber", "subscriber_id"),
    ("POST", "/portal/business-referrals"): ("body", "=subscriber", "giver_subscriber_id"),
    ("GET", "/subscribers/{subscriber_id}"): ("path", "=subscriber", "subscriber_id"),
    ("GET", "/subscribers/{subscriber_id}/renewals"): ("path", "=subscriber", "subscriber_id"),
    ("GET", "/portal/subscribers/{subscriber_id}/profile"): ("path", "=subscriber", "subscriber_id"),
    ("POST", "/portal/subscribers/{subscriber_id}/gallery"): ("path", "=subscriber", "subscriber_id"),
    ("DELETE", "/portal/subscribers/{subscriber_id}/gallery/{item_id}"): ("path", "=subscriber", "subscriber_id"),
    ("POST", "/portal/subscribers/{subscriber_id}/offers"): ("path", "=subscriber", "subscriber_id"),
    ("DELETE", "/portal/subscribers/{subscriber_id}/offers/{offer_id}"): ("path", "=subscriber", "subscriber_id"),
    ("POST", "/portal/subscribers/{subscriber_id}/products"): ("path", "=subscriber", "subscriber_id"),
    ("DELETE", "/portal/subscribers/{subscriber_id}/products/{product_id}"): ("path", "=subscriber", "subscriber_id"),
    ("POST", "/portal/subscribers/{subscriber_id}/success-stories"): ("path", "=subscriber", "subscriber_id"),
    ("DELETE", "/portal/subscribers/{subscriber_id}/success-stories/{story_id}"): ("path", "=subscriber", "subscriber_id"),
    ("POST", "/portal/subscribers/{subscriber_id}/update-request"): ("path", "=subscriber", "subscriber_id"),
    ("GET", "/portal/subscriber/{subscriber_id}/jobs"): ("path", "=subscriber", "subscriber_id"),
    ("POST", "/portal/jobs"): ("body", "=subscriber", "subscriber_id"),
    ("PATCH", "/portal/jobs/{job_id}/status"): ("body", "=subscriber", "subscriber_id"),
    ("PATCH", "/portal/jobs/applications/{application_id}/status"): ("body", "=subscriber", "subscriber_id"),
    ("GET", "/portal/jobs/applied"): ("query", "=beneficiary", "beneficiary_id"),
    ("POST", "/portal/jobs/{job_id}/apply"): ("body", "=beneficiary", "beneficiary_id"),
    ("GET", "/beneficiaries/{beneficiary_id}"): ("path", "=beneficiary", "beneficiary_id"),
    ("GET", "/portal/beneficiaries/{beneficiary_id}/profile"): ("path", "=beneficiary", "beneficiary_id"),
    ("PUT", "/portal/beneficiaries/{beneficiary_id}/profile"): ("path", "=beneficiary", "beneficiary_id"),
}


async def _named_owner(request: Request, rule: tuple) -> tuple:
    place, type_field, id_field = rule
    if place == "body":
        try:
            values = json.loads(await request.body())
        except ValueError:
            values = None
        if not isinstance(values, dict):
            values = {}
    else:
        values = request.query_params if place == "query" else request.path_params
    user_type = type_field[1:] if type_field.startswith("=") else values.get(type_field)
    return user_type, values.get(id_field)


async def guard(request: Request, db: AsyncSession = Depends(get_async_session)) -> None:
    route = (request.method, request.scope["route"].path)
    if route in PUBLIC or route in KEYCLOAK:
        return

    who = await _read_principal(request, db)
    if not who:
        raise HTTPException(status_code=401, detail="Please log in again.")
    request.state.principal = who

    if route in ADMIN_ONLY:
        allowed = who.role == "admin"
    elif who.is_staff or route in ANY_MEMBER:
        allowed = True
    elif route in ANY_SUBSCRIBER:
        allowed = who.role == "subscriber"
    else:
        allowed = route in OWNER and who.owns(*await _named_owner(request, OWNER[route]))
    if not allowed:
        raise HTTPException(status_code=403, detail="You do not have permission to see or change this.")


# ---------------------------------------------------------------------------
# What a member record shows
# ---------------------------------------------------------------------------

# Business details other subscribers can see. Points, totals and plan are left out.
_DIRECTORY_FIELDS = (
    "id", "business_name", "business_category", "business_sub_category", "owner_name", "phone", "whatsapp_number",
    "email", "address", "location", "logo", "established_year", "about_business", "target_customers", "gst_number",
    "joined_date", "ad_image", "ad_description", "ad_start_date", "ad_end_date", "is_deleted",
)


def member_record(row) -> dict:
    """Full subscriber or beneficiary record without the stored password."""
    return {c.name: getattr(row, c.name) for c in row.__table__.columns if c.name != "password_hash"}


def subscriber_view(who: Principal, sub: Subscriber) -> dict:
    """The full record for admin and the subscriber themself; only the business details for anyone else."""
    if who.is_staff or who.owns("subscriber", sub.id):
        return member_record(sub)
    return {f: getattr(sub, f) for f in _DIRECTORY_FIELDS}
