"""
Renewal reminders: notify subscribers one month before their subscription expires.

For every active (not deleted) subscriber whose renewal date falls within the next
REMINDER_WINDOW_DAYS days, a portal notification (category "renewal") is created and,
when Meta WhatsApp credentials are configured, a WhatsApp text is sent.
Each subscriber gets at most one reminder per renewal date (matched on the notification title).

The check runs automatically in the background (see start_renewal_reminder_loop) and
can also be triggered on demand via POST /portal/renewal-reminders/run.
"""
import asyncio
import logging
import re
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import select, and_

from ..models.subscriber import Subscriber
from ..models.portal import PortalNotification
from .whatsapp import send_whatsapp_text

REMINDER_WINDOW_DAYS = 30
CHECK_INTERVAL_SECONDS = 6 * 60 * 60  # every 6 hours while the server is awake
NOTIFICATION_CATEGORY = "renewal"

_DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%m/%d/%Y")


def _parse_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    text = str(value).strip()[:10]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(str(value).strip()).date()
    except ValueError:
        return None


def _add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 Feb
        return d.replace(year=d.year + years, day=28)


def renewal_date_for(sub: Subscriber) -> Optional[date]:
    """Stored renewal date, or joined date + enrollment duration (same rule as the admin screen)."""
    explicit = _parse_date(getattr(sub, "renewal_date", None))
    if explicit:
        return explicit
    joined = _parse_date(getattr(sub, "joined_date", None))
    if not joined:
        return None
    match = re.search(r"(\d+)", getattr(sub, "enrollment_duration", None) or "")
    years = int(match.group(1)) if match else 1
    return _add_years(joined, years)


async def send_renewal_reminders(session_factory, today: Optional[date] = None) -> dict:
    """Create renewal reminders for subscribers expiring within the window. Returns a summary."""
    today = today or datetime.utcnow().date()
    window_end = today + timedelta(days=REMINDER_WINDOW_DAYS)
    sent, skipped = [], 0

    async with session_factory() as db:
        res = await db.execute(select(Subscriber).where(Subscriber.is_deleted == False))  # noqa: E712
        subscribers = res.scalars().all()

        for sub in subscribers:
            renew_on = renewal_date_for(sub)
            if not renew_on or not (today <= renew_on <= window_end):
                continue

            renew_text = renew_on.strftime("%d %b %Y")
            title = f"Subscription renewal due on {renew_text}"

            existing = await db.execute(
                select(PortalNotification.id).where(
                    and_(
                        PortalNotification.user_type == "subscriber",
                        PortalNotification.user_id == sub.id,
                        PortalNotification.category == NOTIFICATION_CATEGORY,
                        PortalNotification.title == title,
                    )
                )
            )
            if existing.first():
                skipped += 1
                continue

            days_left = (renew_on - today).days
            when = "today" if days_left == 0 else f"in {days_left} day{'s' if days_left != 1 else ''}"
            name = sub.owner_name or sub.business_name or "Member"
            message = (
                f"Hi {name}, your WINGS subscription for {sub.business_name or 'your business'} "
                f"expires {when} on {renew_text}. Please renew to keep your listing, rewards and "
                f"referrals active."
            )
            db.add(
                PortalNotification(
                    user_type="subscriber",
                    user_id=sub.id,
                    title=title,
                    message=message,
                    category=NOTIFICATION_CATEGORY,
                )
            )
            await db.commit()

            phone = sub.whatsapp_number or sub.phone
            if phone:
                # WhatsApp call is blocking; run it off the event loop.
                await asyncio.to_thread(send_whatsapp_text, phone, message)

            sent.append({"subscriber_id": sub.id, "business_name": sub.business_name, "renewal_date": renew_on.isoformat()})

    summary = {"checked_on": today.isoformat(), "window_days": REMINDER_WINDOW_DAYS, "sent": len(sent), "already_reminded": skipped, "reminders": sent}
    logging.info("Renewal reminders: %s sent, %s already reminded", len(sent), skipped)
    return summary


async def upcoming_renewals(session_factory, today: Optional[date] = None, days: int = REMINDER_WINDOW_DAYS) -> list:
    """Subscribers whose subscription expires within `days` days (for admin screens)."""
    today = today or datetime.utcnow().date()
    end = today + timedelta(days=days)
    async with session_factory() as db:
        res = await db.execute(select(Subscriber).where(Subscriber.is_deleted == False))  # noqa: E712
        out = []
        for sub in res.scalars().all():
            renew_on = renewal_date_for(sub)
            if renew_on and today <= renew_on <= end:
                out.append({
                    "id": sub.id,
                    "business_name": sub.business_name,
                    "owner_name": sub.owner_name,
                    "phone": sub.phone,
                    "whatsapp_number": sub.whatsapp_number,
                    "renewal_date": renew_on.isoformat(),
                    "days_left": (renew_on - today).days,
                })
        return sorted(out, key=lambda r: r["days_left"])


async def _loop(get_session_factory):
    await asyncio.sleep(30)  # let startup finish first
    while True:
        try:
            await send_renewal_reminders(get_session_factory())
        except Exception as exc:  # never let the loop die
            logging.warning("Renewal reminder run failed: %s", exc)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


def start_renewal_reminder_loop(get_session_factory) -> asyncio.Task:
    """Start the background reminder loop. get_session_factory returns the current session maker."""
    return asyncio.create_task(_loop(get_session_factory))
