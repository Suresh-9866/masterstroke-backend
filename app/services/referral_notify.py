"""WhatsApp notice to the subscriber who received a business referral.

Uses the Meta WhatsApp Cloud API credentials already used elsewhere in the backend:
    META_WA_PHONE_NUMBER_ID, META_WA_ACCESS_TOKEN
Optional:
    META_WA_REFERRAL_TEMPLATE        approved template name; its body takes 4 parameters:
                                     {{1}} receiver name, {{2}} giver business, {{3}} amount, {{4}} description
    META_WA_REFERRAL_TEMPLATE_LANG   template language code (default "en")

Meta only delivers free-form text to a number that messaged the business in the last 24 hours,
so production use needs the approved template. Without it, a plain text message is attempted.
"""
import os

import httpx

from .whatsapp import send_whatsapp_text


def _clean(phone: str) -> str:
    digits = "".join(filter(str.isdigit, phone or ""))
    if len(digits) == 10:
        digits = "91" + digits
    return digits


def build_referral_message(receiver_name: str, giver_business: str, giver_owner: str, amount: float, description: str) -> str:
    amt = f"₹{amount:,.0f}" if float(amount).is_integer() else f"₹{amount:,.2f}"
    who = f"{giver_business} ({giver_owner})" if giver_owner else giver_business
    lines = [
        f"🎉 Hello {receiver_name},",
        "",
        f"{who} has recorded a WINGS business referral of {amt} given to your business.",
    ]
    if description:
        lines.append(f"Details: {description}")
    lines += ["", "Open your WINGS portal > My Business > Transactions & History to view it."]
    return "\n".join(lines)


def send_business_referral_whatsapp(
    to_phone: str,
    receiver_name: str,
    giver_business: str,
    giver_owner: str,
    amount: float,
    description: str,
) -> str:
    """Returns "sent", "failed", "not_configured" or "no_number"."""
    phone = _clean(to_phone)
    if not phone:
        return "no_number"

    phone_number_id = os.getenv("META_WA_PHONE_NUMBER_ID", "")
    access_token = os.getenv("META_WA_ACCESS_TOKEN", "")
    text = build_referral_message(receiver_name, giver_business, giver_owner, amount, description)

    if not phone_number_id or not access_token:
        print(f"[WhatsApp Referral] Not configured; would send to +{phone}:\n{text}")
        return "not_configured"

    template = os.getenv("META_WA_REFERRAL_TEMPLATE", "").strip()
    if not template:
        return "sent" if send_whatsapp_text(phone, text) else "failed"

    amt = f"₹{amount:,.0f}" if float(amount).is_integer() else f"₹{amount:,.2f}"
    params = [receiver_name, f"{giver_business} ({giver_owner})" if giver_owner else giver_business, amt, description or "-"]
    payload = {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "template",
        "template": {
            "name": template,
            "language": {"code": os.getenv("META_WA_REFERRAL_TEMPLATE_LANG", "en")},
            "components": [
                {"type": "body", "parameters": [{"type": "text", "text": str(p)[:1000]} for p in params]}
            ],
        },
    }
    try:
        with httpx.Client(timeout=10.0) as client:
            res = client.post(
                f"https://graph.facebook.com/v18.0/{phone_number_id}/messages",
                json=payload,
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            )
            print(f"[WhatsApp Referral] Status: {res.status_code}, Response: {res.text}")
            return "sent" if res.status_code == 200 else "failed"
    except Exception as exc:  # network errors must never break the referral save
        print(f"[WhatsApp Referral] Failed to send to +{phone}: {exc}")
        return "failed"
