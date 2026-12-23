"""Quarterly reward rates for business given by a subscriber.

Quarters are Jan-Mar, Apr-Jun, Jul-Sep and Oct-Dec. The business a subscriber gives within one
quarter decides the rate for that whole quarter, and the total starts again from zero in the next.
Entries for bulk businesses do not count towards the total.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.business_referral import BusinessReferralGiven
from ..models.portal import RewardRecord
from ..models.subscriber import Subscriber
from .reward_rules import business_points, is_bulk, tier_rate

_QUARTER_NAMES = ("Jan - Mar", "Apr - Jun", "Jul - Sep", "Oct - Dec")


def india_today() -> date:
    """Quarters change at midnight in India, not at midnight UTC."""
    return (datetime.utcnow() + timedelta(hours=5, minutes=30)).date()


def quarter_of(day: date) -> dict:
    index = (day.month - 1) // 3
    start = date(day.year, index * 3 + 1, 1)
    next_start = date(day.year + 1, 1, 1) if index == 3 else date(day.year, index * 3 + 4, 1)
    return {
        "label": f"{_QUARTER_NAMES[index]} {day.year}",
        "start": start.isoformat(),
        "end": (next_start - timedelta(days=1)).isoformat(),
    }


async def _earning_entries(db: AsyncSession, rules: dict, subscriber_id: int, quarter: dict) -> list[BusinessReferralGiven]:
    rows = (await db.execute(
        select(BusinessReferralGiven, Subscriber.business_sub_category)
        .outerjoin(Subscriber, Subscriber.id == BusinessReferralGiven.receiver_subscriber_id)
        .where(
            BusinessReferralGiven.giver_subscriber_id == subscriber_id,
            BusinessReferralGiven.transaction_date >= quarter["start"],
            BusinessReferralGiven.transaction_date <= quarter["end"],
        )
        .order_by(BusinessReferralGiven.id)
    )).all()
    return [r for r, sub_category in rows if not is_bulk(rules, r.receiver_category, sub_category)]


def _status(rules: dict, quarter: dict, total: float) -> dict:
    upcoming = [t for t in rules["quarter_tiers"] if t["from_amount"] > total]
    return {
        **quarter,
        "total": total,
        "rate": tier_rate(rules, total),
        "base_rate": rules["points_per_100"],
        "tiers": rules["quarter_tiers"],
        "next_tier": min(upcoming, key=lambda t: t["from_amount"]) if upcoming else None,
    }


async def quarter_status(db: AsyncSession, rules: dict, subscriber_id: int, day: date) -> dict:
    quarter = quarter_of(day)
    entries = await _earning_entries(db, rules, subscriber_id, quarter)
    return _status(rules, quarter, round(sum(e.amount for e in entries), 2))


def new_reward_record(entry: BusinessReferralGiven, points: int) -> RewardRecord:
    return RewardRecord(
        user_type="subscriber",
        user_id=entry.giver_subscriber_id,
        event_type="business_given",
        business_name=entry.receiver_business_name,
        details=f"Business referral given to {entry.receiver_business_name}: {entry.description}"[:250],
        business_date=entry.transaction_date,
        business_given_amount=entry.amount,
        eligible_reward=float(points),
        claimed_reward=0.0,
        remaining_reward=float(points),
        claim_status="Available",
    )


async def apply_quarter_rate(db: AsyncSession, rules: dict, subscriber_id: int, day: date) -> dict:
    """Bring every entry of the quarter up to the rate its total has reached.

    Points already given are never lowered. The caller commits.
    """
    quarter = quarter_of(day)
    entries = await _earning_entries(db, rules, subscriber_id, quarter)
    status = _status(rules, quarter, round(sum(e.amount for e in entries), 2))

    records = (await db.execute(select(RewardRecord).where(
        RewardRecord.user_type == "subscriber",
        RewardRecord.user_id == subscriber_id,
        RewardRecord.event_type == "business_given",
        RewardRecord.business_date >= quarter["start"],
        RewardRecord.business_date <= quarter["end"],
    ))).scalars().all()
    # A reward record has no link to its entry, so they are paired by what was saved in both.
    by_key = defaultdict(list)
    for r in records:
        by_key[(r.business_name, r.business_date, r.business_given_amount, int(r.eligible_reward or 0))].append(r)

    for e in entries:
        old = e.reward_points or 0
        points = business_points(e.amount, status["rate"])
        if points <= old:
            continue
        matches = by_key[(e.receiver_business_name, e.transaction_date, e.amount, old)]
        if matches:
            record = matches.pop()
            record.eligible_reward = float(points)
            record.remaining_reward = float(points) - (record.claimed_reward or 0.0)
        elif old == 0:
            db.add(new_reward_record(e, points))
        else:
            continue  # no reward record to raise, so leave the entry as it is
        e.reward_points = points
    return status
