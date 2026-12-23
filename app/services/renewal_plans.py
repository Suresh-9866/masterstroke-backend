"""
Subscriber renewal plans.

Each subscription plan sets how many times the subscriber is allowed to renew:

    Plan          Subscription period (example)   Number of renewals allowed
    1-Year Plan   2027-2028                        1
    2-Year Plan   2028-2030                        2
    3-Year Plan   2030-2033                        3
    4-Year Plan   2033-2037                        4

New subscribers are offered 1 to 4 years. 5-year plans stay here for existing subscribers.

The plan length (enrollment_duration) and the renewal count are separate things:
- enrollment_duration decides how far each renewal moves the renewal date (1, 2, 3, 4 or 5 years).
- Subscriber.number_of_renewals counts renewals actually completed, and can never
  go past the plan's allowance.

Change RENEWAL_LIMITS below to change the allowance for a plan.
"""
import re
from typing import Optional

# plan length in years -> number of renewals allowed on that plan
RENEWAL_LIMITS = {1: 1, 2: 2, 3: 3, 4: 4, 5: 5}

PLAN_LABELS = {1: "1-Year Plan", 2: "2-Year Plan", 3: "3-Year Plan", 4: "4-Year Plan", 5: "5-Year Plan"}


def plan_years(enrollment_duration: Optional[str]) -> int:
    """Years in a plan label such as "1 Year" / "5 Years" (defaults to 1)."""
    match = re.search(r"(\d+)", enrollment_duration or "")
    years = int(match.group(1)) if match else 1
    return years if years > 0 else 1


def allowed_renewals(enrollment_duration: Optional[str]) -> int:
    """How many renewals the subscriber's plan allows. Older plans not in the table allow one per year."""
    years = plan_years(enrollment_duration)
    return RENEWAL_LIMITS.get(years, years)


def renewal_summary(sub) -> dict:
    """Plan, completed renewals and what is left, for API responses."""
    allowed = allowed_renewals(getattr(sub, "enrollment_duration", None))
    completed = max(0, getattr(sub, "number_of_renewals", 0) or 0)
    years = plan_years(getattr(sub, "enrollment_duration", None))
    return {
        "plan_name": PLAN_LABELS.get(years, f"{years}-Year Plan"),
        "plan_years": years,
        "allowed_renewals": allowed,
        "completed_renewals": completed,
        "renewals_remaining": max(0, allowed - completed),
        "can_renew": completed < allowed,
    }
