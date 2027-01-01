"""Transactional SMS tool (Brevo).

Sends booking details by SMS. Used when the caller wants a text confirmation.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.local", override=False)

logger = logging.getLogger("flowcheq-sms")

BREVO_SMS_URL = "https://api.brevo.com/v3/transactionalSMS/sms"


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _s(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def sms_configured() -> bool:
    return bool(_env("BREVO_API_KEY") and _env("SMS_SENDER"))


def _normalize_phone(phone: str) -> str:
    raw = _s(phone).replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    if not raw:
        return ""
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    if not raw.startswith("+") and raw.isdigit():
        # Assume Nigerian local number when no country code is supplied.
        if raw.startswith("0"):
            raw = "+234" + raw[1:]
        elif len(raw) == 10 and raw.startswith("0"):
            # UAE local format 05x... becomes +9715x...
            raw = "+971" + raw[1:]
        else:
            raw = "+" + raw
    return raw


def build_booking_sms(appointment: dict) -> str:
    name = _s(appointment.get("customer_name") or appointment.get("name")) or "there"
    title = _s(appointment.get("title")) or "Appointment"
    when = _s(appointment.get("start_time_local")) or _s(appointment.get("start_time")) or "scheduled time"
    business = _env("BUSINESS_NAME") or "Flowcheq"
    location = _env("BUSINESS_LOCATION") or "online"
    lines = [
        f"{business}: booking confirmed for {name}.",
        f"{title} - {when}.",
        f"Location: {location}.",
    ]
    cancel = _s(appointment.get("cancel_url"))
    reschedule = _s(appointment.get("reschedule_url"))
    if reschedule:
        lines.append(f"Reschedule: {reschedule}")
    if cancel:
        lines.append(f"Cancel: {cancel}")
    lines.append("Reply STOP to opt out.")
    return " ".join(lines)


async def send_sms(phone_number: str, message: str, *, sender: str = "") -> dict:
    """Send a transactional SMS via Brevo. Never raises."""
    to = _normalize_phone(phone_number)
    if not to:
        return {"ok": False, "error": "A valid phone number is required."}
    if not _s(message):
        return {"ok": False, "error": "SMS message is empty."}

    api_key = _env("BREVO_API_KEY")
    sms_sender = _s(sender) or _env("SMS_SENDER")
    if not api_key:
        return {"ok": False, "error": "BREVO_API_KEY is not configured."}
    if not sms_sender:
        return {"ok": False, "error": "SMS_SENDER is not configured (Brevo sender name/number)."}

    if _env("SMS_DRY_RUN").lower() in ("1", "true", "yes", "on"):
        logger.info("SMS_DRY_RUN to=%s message=%r", to, message[:160])
        return {"ok": True, "dry_run": True, "to": to, "message": message}

    payload = {
        "sender": sms_sender,
        "recipient": to,
        "content": message[:1600],
        "type": "transactional",
        "tag": "flowcheq-booking",
    }
    headers = {
        "api-key": api_key,
        "accept": "application/json",
        "content-type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(BREVO_SMS_URL, headers=headers, json=payload)
        if resp.status_code >= 400:
            detail = resp.text[:500]
            try:
                data = resp.json()
                detail = data.get("message") or detail
            except Exception:
                pass
            logger.error("Brevo SMS failed (%s): %s", resp.status_code, detail)
            return {"ok": False, "status": resp.status_code, "error": detail}
        data = resp.json() if resp.content else {}
        return {
            "ok": True,
            "to": to,
            "message_id": data.get("messageId") or data.get("reference"),
            "status": resp.status_code,
        }
    except Exception as exc:
        logger.exception("Brevo SMS send failed")
        return {"ok": False, "error": str(exc)[:500]}


async def send_booking_sms(appointment: dict, phone_number: str = "") -> dict:
    to = _s(phone_number) or _s(appointment.get("customer_phone")) or _s(appointment.get("phone"))
    if not to:
        return {"ok": False, "error": "No phone number available for SMS."}
    message = build_booking_sms(appointment)
    result = await send_sms(to, message)
    result["to"] = result.get("to") or _normalize_phone(to)
    return result
