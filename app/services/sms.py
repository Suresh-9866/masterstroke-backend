"""Pluggable OTP delivery for portal password resets.

Pick the provider with the SMS_PROVIDER environment variable:

  console   (default) Prints the OTP in the backend console only. For local development.
  msg91     MSG91 OTP API. Needs MSG91_AUTH_KEY and MSG91_OTP_TEMPLATE_ID (a DLT-approved
            OTP template whose variable is the OTP).
  whatsapp  Meta WhatsApp Cloud API with an approved *authentication* template. Needs
            META_WA_PHONE_NUMBER_ID, META_WA_ACCESS_TOKEN and META_WA_OTP_TEMPLATE
            (optionally META_WA_OTP_TEMPLATE_LANG, default "en_US").

send_otp() returns (delivered, channel). It never raises, so a provider outage turns
into a clear "could not send" message instead of a server error.
"""
import logging
import os

import httpx

log = logging.getLogger("wings.sms")


def _india_msisdn(phone: str) -> str:
    digits = "".join(filter(str.isdigit, phone or ""))
    if len(digits) == 10:
        digits = "91" + digits
    return digits


def provider_name() -> str:
    return (os.getenv("SMS_PROVIDER") or "console").strip().lower()


def _send_console(phone: str, otp: str, minutes: int) -> bool:
    print(f"[OTP] Password reset code for +{_india_msisdn(phone)}: {otp} (valid {minutes} min)")
    return True


def _send_msg91(phone: str, otp: str, minutes: int) -> bool:
    auth_key = os.getenv("MSG91_AUTH_KEY", "")
    template_id = os.getenv("MSG91_OTP_TEMPLATE_ID", "")
    if not auth_key or not template_id:
        log.error("SMS_PROVIDER=msg91 but MSG91_AUTH_KEY / MSG91_OTP_TEMPLATE_ID are not set")
        return False
    try:
        with httpx.Client(timeout=10.0) as client:
            res = client.post(
                "https://control.msg91.com/api/v5/otp",
                params={
                    "template_id": template_id,
                    "mobile": _india_msisdn(phone),
                    "otp": otp,
                    "otp_expiry": minutes,
                },
                headers={"authkey": auth_key, "Content-Type": "application/json"},
                json={},
            )
        ok = res.status_code == 200 and '"error"' not in res.text.lower()
        if not ok:
            log.error("MSG91 OTP send failed [%s]: %s", res.status_code, res.text[:300])
        return ok
    except Exception as exc:  # network errors etc.
        log.error("MSG91 OTP send error: %s", exc)
        return False


def _send_whatsapp(phone: str, otp: str, minutes: int) -> bool:
    phone_number_id = os.getenv("META_WA_PHONE_NUMBER_ID", "")
    access_token = os.getenv("META_WA_ACCESS_TOKEN", "")
    template = os.getenv("META_WA_OTP_TEMPLATE", "")
    lang = os.getenv("META_WA_OTP_TEMPLATE_LANG", "en_US")
    if not phone_number_id or not access_token or not template:
        log.error("SMS_PROVIDER=whatsapp but META_WA_* / META_WA_OTP_TEMPLATE are not set")
        return False
    payload = {
        "messaging_product": "whatsapp",
        "to": _india_msisdn(phone),
        "type": "template",
        "template": {
            "name": template,
            "language": {"code": lang},
            "components": [
                {"type": "body", "parameters": [{"type": "text", "text": otp}]},
                # Authentication templates carry a "copy code" button that also takes the OTP.
                {"type": "button", "sub_type": "url", "index": "0",
                 "parameters": [{"type": "text", "text": otp}]},
            ],
        },
    }
    try:
        with httpx.Client(timeout=10.0) as client:
            res = client.post(
                f"https://graph.facebook.com/v18.0/{phone_number_id}/messages",
                json=payload,
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if res.status_code != 200:
            log.error("WhatsApp OTP send failed [%s]: %s", res.status_code, res.text[:300])
        return res.status_code == 200
    except Exception as exc:
        log.error("WhatsApp OTP send error: %s", exc)
        return False


def send_otp(phone: str, otp: str, minutes: int = 10) -> tuple[bool, str]:
    provider = provider_name()
    if provider == "msg91":
        return _send_msg91(phone, otp, minutes), "msg91"
    if provider == "whatsapp":
        return _send_whatsapp(phone, otp, minutes), "whatsapp"
    return _send_console(phone, otp, minutes), "console"
