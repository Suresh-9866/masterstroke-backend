"""Reward point rules set by the WINGS owner.

The values live in app_settings, so the admin can change them on the Rewards page without a
code change. DEFAULT_RULES holds the owner's rules of 22 Dec 2026. A value of None means the
owner has not decided it yet: no points are given for it, and screens say "to be set".
"""
import json
import math
import re
from datetime import date
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from .app_settings import get_setting, save_setting
from .renewal_plans import plan_years

REWARD_RULES_KEY = "reward_rules"

DEFAULT_RULES = {
    # A new subscriber's own points: plan length in years -> points. Renewals add none, and the
    # member who brought them in gets none.
    "subscriber_induction": {"1": 2500, "2": 5000, "3": 7500, "4": 10000},
    # Added for every plan year after the 4th: 5 years 12500, 6 years 15000, and so on.
    "subscriber_induction_extra_year": 2500,
    # Beneficiary induction.
    "beneficiary_student_job_seeker": 25,
    "beneficiary_other": 50,
    # Business given: points for every full ₹100.
    "points_per_100": 2,
    # Higher rates once the business given in one calendar quarter reaches from_amount (₹).
    # The rate applies to the whole quarter; see quarter_rewards.py.
    "quarter_tiers": [
        {"from_amount": 25000, "points_per_100": 3},
        {"from_amount": 50000, "points_per_100": 4},
    ],
    # A subscriber can claim once the available balance reaches this many points.
    "claim_min_points": 10000,
    # Bulk businesses do not earn reward points.
    "bulk_points_per_100": 0,
    # A business is bulk when its category or sub-category contains one of these words.
    "bulk_categories": ["construction", "contruction", "builder", "real estate", "jewel", "used car", "new car", "cars", "interior"],
    # Plan and beneficiary induction points add to the claimable balance. None: for every member, old and new.
    # A date (YYYY-MM-DD) limits this to members added on or after it.
    "induction_claimable_from": None,
}


async def get_rules(db: AsyncSession) -> dict:
    saved = await get_setting(db, REWARD_RULES_KEY)
    try:
        data = json.loads(saved) if saved else {}
    except (ValueError, TypeError):
        data = {}
    return {k: data.get(k, default) for k, default in DEFAULT_RULES.items()}


async def save_rules(db: AsyncSession, rules: dict) -> None:
    await save_setting(db, REWARD_RULES_KEY, json.dumps({k: rules[k] for k in DEFAULT_RULES}))


def is_bulk(rules: dict, category: Optional[str], sub_category: Optional[str] = None) -> bool:
    text = f"{category or ''} | {sub_category or ''}".casefold()
    return any(word.casefold() in text for word in rules["bulk_categories"] if word.strip())


def rate_for(rules: dict, category: Optional[str], sub_category: Optional[str] = None) -> Optional[float]:
    """Points per ₹100 for business given to a business of this category (None: not set yet)."""
    return rules["bulk_points_per_100"] if is_bulk(rules, category, sub_category) else rules["points_per_100"]


def tier_rate(rules: dict, quarter_total: float) -> Optional[float]:
    """Points per ₹100 for a quarter in which this much business was given."""
    reached = [t for t in rules["quarter_tiers"] if quarter_total >= t["from_amount"]]
    return max(reached, key=lambda t: t["from_amount"])["points_per_100"] if reached else rules["points_per_100"]


def business_points(amount: Optional[float], rate: Optional[float]) -> int:
    if not amount or amount <= 0 or not rate:
        return 0
    return int(math.floor(math.floor(amount / 100.0) * rate + 1e-9))


def subscriber_induction_points(rules: dict, enrollment_duration: Optional[str]) -> Optional[int]:
    years = plan_years(enrollment_duration)
    by_plan = rules["subscriber_induction"]
    if years <= 4:
        return by_plan.get(str(years))
    four, extra = by_plan.get("4"), rules["subscriber_induction_extra_year"]
    return None if four is None or extra is None else four + (years - 4) * extra


def beneficiary_induction_points(rules: dict, occupation: Optional[str]) -> Optional[int]:
    if re.search(r"\bstudents?\b|\bjob[\s-]*seekers?\b", occupation or "", re.I):
        return rules["beneficiary_student_job_seeker"]
    return rules["beneficiary_other"]


def induction_claimable(rules: dict, created_at) -> bool:
    """Uses the day the member was added, not the editable joined date."""
    start = rules["induction_claimable_from"]
    return not start or bool(created_at and created_at.date() >= date.fromisoformat(start))


def points_label(points: Optional[int]) -> str:
    return f"Eligible ({points} Pts)" if points is not None else "Points to be set"
