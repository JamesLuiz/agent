"""EmailJS REST delivery mirroring Dubai-estate server/emailjs.ts.

Uses the same templates (EMAILJS_TEMPLATE_ID_TEAM / _CONFIRM) and env contract.
"""
from __future__ import annotations

import asyncio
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

DEFAULT_API_URL = "https://api.emailjs.com/api/v1.0/email/send"
MIN_GAP = 1.1
logger = logging.getLogger("flowcheq-emailjs")


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def configured() -> bool:
    return all(_env(n) for n in (
        "EMAILJS_SERVICE_ID", "EMAILJS_PUBLIC_KEY", "EMAILJS_PRIVATE_KEY",
        "EMAILJS_TEMPLATE_ID_TEAM", "EMAILJS_TEMPLATE_ID_CONFIRM",
        "CONTACT_RECIPIENT_EMAIL",
    ))


def _config() -> dict[str, str]:
    return {
        "service_id": _env("EMAILJS_SERVICE_ID"),
        "public_key": _env("EMAILJS_PUBLIC_KEY"),
        "private_key": _env("EMAILJS_PRIVATE_KEY"),
        "team_template": _env("EMAILJS_TEMPLATE_ID_TEAM"),
        "confirm_template": _env("EMAILJS_TEMPLATE_ID_CONFIRM"),
        "team_recipient": _env("CONTACT_RECIPIENT_EMAIL"),
        "api_url": _env("EMAILJS_API_URL") or DEFAULT_API_URL,
    }


async def _send(template_id: str, params: dict[str, Any]) -> bool:
    cfg = _config()
    payload = {
        "service_id": cfg["service_id"],
        "template_id": template_id,
        "user_id": cfg["public_key"],
        "accessToken": cfg["private_key"],
        "template_params": params,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(cfg["api_url"], json=payload)
        if r.status_code == 200:
            return True
        body = r.text[:500].replace("\n", " ").strip()
        logger.error("EmailJS rejected template %s: HTTP %s - %s", template_id, r.status_code, body)
        return False
    except Exception as exc:
        logger.exception("EmailJS request failed for template %s: %s", template_id, exc)
        return False


async def send_call_summary(
    full_name: str,
    work_email: str,
    whatsapp: str,
    brokerage: str,
    interest: str,
    conversation_summary: str,
    reference_id: str = "",
) -> dict[str, bool]:
    if not configured():
        logger.error("EmailJS call-summary email is not configured")
        return {"ok": False, "team": False, "error": "EmailJS is not configured"}
    cfg = _config()
    team_params = {
        "to_email": cfg["team_recipient"],
        "reply_to": work_email or cfg["team_recipient"],
        "full_name": full_name or "Unknown caller",
        "work_email": work_email or "not provided",
        "whatsapp": whatsapp or "not provided",
        "brokerage": brokerage or "not provided",
        "interest": interest or "General enquiry",
        "reference_id": reference_id or "CALL",
        "received_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "conversation_summary": conversation_summary or "No summary captured.",
    }
    ok = await _send(cfg["team_template"], team_params)
    return {"ok": ok, "team": ok}


async def send_confirmation_and_team(
    full_name: str,
    work_email: str,
    reference_id: str,
    meeting_time_utc: str = "",
    conversation_summary: str = "",
) -> dict[str, bool]:
    if not configured():
        missing = [
            name for name in (
                "EMAILJS_SERVICE_ID", "EMAILJS_PUBLIC_KEY", "EMAILJS_PRIVATE_KEY",
                "EMAILJS_TEMPLATE_ID_TEAM", "EMAILJS_TEMPLATE_ID_CONFIRM",
                "CONTACT_RECIPIENT_EMAIL",
            ) if not _env(name)
        ]
        logger.error("EmailJS is not configured; missing: %s", ", ".join(missing))
        return {"team": False, "confirm": False}
    cfg = _config()
    team_params = {
        "to_email": cfg["team_recipient"],
        "reply_to": work_email,
        "full_name": full_name,
        "work_email": work_email,
        "reference_id": reference_id,
        "meeting_time": meeting_time_utc,
        "conversation_summary": conversation_summary or "No conversation summary captured.",
    }
    confirm_params = {
        "to_email": work_email,
        "reply_to": cfg["team_recipient"],
        "full_name": full_name,
        "reference_id": reference_id,
        "meeting_time": meeting_time_utc,
        "conversation_summary": conversation_summary or "No conversation summary captured.",
    }
    team_ok = await _send(cfg["team_template"], team_params)
    await asyncio.sleep(MIN_GAP)
    confirm_ok = await _send(cfg["confirm_template"], confirm_params)
    return {
        "ok": team_ok or confirm_ok,
        "team": team_ok,
        "confirm": confirm_ok,
    }
