"""Server-side field validation shared by the admin, subscriber and beneficiary APIs.

Mirrors the rules in the frontend's src/utils/validation.ts so both sides
accept and reject the same values. Each helper raises HTTP 422 with a clear
message naming the field.
"""
import re
from typing import Any, Mapping, Optional

from fastapi import HTTPException

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
_WEBSITE_RE = re.compile(r"^(https?://)?(www\.)?[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(/.*)?$")
_GST_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")


def fail(label: str, message: str) -> None:
    raise HTTPException(status_code=422, detail=f"{label}: {message}")


def _blank(value: Optional[str]) -> bool:
    return value is None or not str(value).strip()


def check_phone(value: Optional[str], label: str = "Phone number", required: bool = False) -> None:
    """Indian mobile: 10 digits starting 6-9, optionally prefixed with +91, 91 or 0."""
    if _blank(value):
        if required:
            fail(label, "is required")
        return
    cleaned = re.sub(r"[\s\-()]", "", str(value))
    if not re.fullmatch(r"\+?\d+", cleaned):
        fail(label, "should only contain digits")
    core = cleaned
    if core.startswith("+91"):
        core = core[3:]
    elif core.startswith("91") and len(core) == 12:
        core = core[2:]
    elif core.startswith("0") and len(core) == 11:
        core = core[1:]
    if not re.fullmatch(r"[6-9]\d{9}", core):
        fail(label, "must be a valid 10-digit mobile number starting with 6, 7, 8 or 9")


def check_email(value: Optional[str], label: str = "Email", required: bool = False) -> None:
    if _blank(value):
        if required:
            fail(label, "is required")
        return
    v = str(value).strip()
    if len(v) > 254 or ".." in v or not _EMAIL_RE.fullmatch(v):
        fail(label, "must be a valid email address (e.g. name@example.com)")


def check_website_or_email(value: Optional[str], label: str = "Website") -> None:
    """Subscriber 'email' column holds either a website or an email address."""
    if _blank(value):
        return
    v = str(value).strip()
    if "@" in v:
        check_email(v, label)
    elif not _WEBSITE_RE.fullmatch(v):
        fail(label, "must be a valid website (e.g. sample.com) or email address")


def check_required(value: Optional[str], label: str) -> None:
    if _blank(value):
        fail(label, "is required")


def check_gst(value: Optional[str], label: str = "GST number") -> None:
    if _blank(value):
        return
    if not _GST_RE.fullmatch(str(value).strip().upper()):
        fail(label, "must be a valid 15-character GSTIN (e.g. 22AAAAA0000A1Z5)")


def check_non_negative(value: Any, label: str) -> None:
    if value is None:
        return
    try:
        if float(value) < 0:
            fail(label, "cannot be negative")
    except (TypeError, ValueError):
        fail(label, "must be a number")


def check_fields(data: Mapping[str, Any], rules: Mapping[str, tuple]) -> None:
    """Run (checker, label) rules for the keys present in `data` (for partial updates)."""
    for key, (checker, label) in rules.items():
        if key in data:
            checker(data[key], label)


def check_changed_fields(data: Mapping[str, Any], current: Any, rules: Mapping[str, tuple]) -> None:
    """For updates: validate only fields whose value is actually changing.

    Full-record PUTs (e.g. the renewal button) resend every field, so an older
    record holding a legacy value must not be blocked unless that value is edited.
    """
    for key, (checker, label) in rules.items():
        if key not in data:
            continue
        new_val = data[key]
        old_val = getattr(current, key, None)
        if (new_val or "") == (old_val or ""):
            continue
        checker(new_val, label)
