"""EmailJS REST delivery mirroring Dubai-estate server/emailjs.ts.

Uses the same templates (EMAILJS_TEMPLATE_ID_TEAM / _CONFIRM) and sends the
full enquiry contract the templates expect: reference, received_at (Dubai
time), whatsapp, brokerage, agent_count, role, interest, consent and, when a
meeting was booked, meeting_time (with the join link appended so the current
dashboard templates show it without re-pasting) plus meeting_link params.

Delivery rule (enforced by the agent): the team ticket goes out for every
enquiry; the customer confirmation only when a meeting was actually booked.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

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

_send_lock = asyncio.Lock()
_last_send_at = 0.0


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def configured() -> bool:
    return all(_env(n) for n in (
        "EMAILJS_SERVICE_ID", "EMAILJS_PUBLIC_KEY", "EMAILJS_PRIVATE_KEY",
        "EMAILJS_TEMPLATE_ID_TEAM", "EMAILJS_TEMPLATE_ID_CONFIRM",
        "CONTACT_RECIPIENT_EMAIL",
    ))


def _missing() -> list[str]:
    return [
        name for name in (
            "EMAILJS_SERVICE_ID", "EMAILJS_PUBLIC_KEY", "EMAILJS_PRIVATE_KEY",
            "EMAILJS_TEMPLATE_ID_TEAM", "EMAILJS_TEMPLATE_ID_CONFIRM",
            "CONTACT_RECIPIENT_EMAIL",
        ) if not _env(name)
    ]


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


def format_dubai_time(iso: str) -> str:
    """Format an ISO timestamp like the site: 'Jan 3, 2027, 10:00 AM GMT+4'."""
    try:
        dt = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(ZoneInfo("Asia/Dubai"))
        hour12 = local.hour % 12 or 12
        ampm = "AM" if local.hour < 12 else "PM"
        return f"{local:%b} {local.day}, {local.year}, {hour12}:{local:%M} {ampm} GMT+4"
    except Exception:
        return iso or ""


async def _send_template(template_id: str, params: dict[str, str]) -> bool:
    cfg = _config()
    payload = {
        "service_id": cfg["service_id"],
        "template_id": template_id,
        "user_id": cfg["public_key"],
        "accessToken": cfg["private_key"],
        "template_params": params,
    }
    global _last_send_at
    async with _send_lock:
        gap = _last_send_at + MIN_GAP - asyncio.get_running_loop().time()
        if gap > 0:
            await asyncio.sleep(gap)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(cfg["api_url"], json=payload)
                status = r.status_code
                body = r.text[:500]
                if status >= 400 and (status == 429 or status >= 500):
                    await asyncio.sleep(1.2)
                    r = await client.post(cfg["api_url"], json=payload)
                    status = r.status_code
                    body = r.text[:500]
        except Exception as exc:
            logger.exception("EmailJS request failed for template %s", template_id)
            _last_send_at = asyncio.get_running_loop().time()
            return False
        _last_send_at = asyncio.get_running_loop().time()
    if status == 200:
        return True
    logger.error(
        "EmailJS rejected template %s: HTTP %s - %s",
        template_id, status, body.replace("\n", " ").strip(),
    )
    return False


def _s(value: object | None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _meeting_link(fields: dict[str, Any]) -> str:
    return (
        _s(fields.get("meeting_link"))
        or _s(fields.get("meet_link"))
        or _s(fields.get("hangout_link"))
        or _s(fields.get("html_link"))
    )


def _interest_with_meeting(fields: dict[str, Any]) -> str:
    interest = _s(fields.get("interest")) or "General enquiry"
    summary = _s(fields.get("conversation_summary"))
    meeting_time_utc = _s(fields.get("meeting_time_utc"))
    link = _meeting_link(fields)
    text = interest
    if summary:
        text = f"{text}. Summary: {summary[:400]}"
    if meeting_time_utc:
        text += f". Demo meeting booked for {format_dubai_time(meeting_time_utc)} (Dubai time) via the voice assistant."
        if link:
            text += f" Join here: {link}"
    return text


def _meeting_params(fields: dict[str, Any]) -> dict[str, str]:
    meeting_time_utc = _s(fields.get("meeting_time_utc"))
    link = _meeting_link(fields)
    meeting_time = ""
    if meeting_time_utc:
        meeting_time = format_dubai_time(meeting_time_utc)
        if link:
            meeting_time = f"{meeting_time} - Join: {link}"
    return {
        "source": _s(fields.get("source")) or "voice assistant",
        "meeting_booked": "Yes" if meeting_time_utc else "No",
        "meeting_time": meeting_time or "To be confirmed",
        "meeting_time_utc": meeting_time_utc,
        "meeting_title": _s(fields.get("meeting_title") or fields.get("title")),
        "meeting_summary": _s(fields.get("conversation_summary"))[:1000],
        "meeting_link": link,
        "meeting_html_link": _s(fields.get("html_link")),
        "google_event_id": _s(fields.get("google_event_id") or fields.get("event_id")),
        "meeting_cancel_url": "",
        "meeting_reschedule_url": "",
    }


def _team_params(fields: dict[str, Any]) -> dict[str, str]:
    cfg = _config()
    received_at = _s(fields.get("received_at")) or datetime.now(timezone.utc).isoformat()
    return {
        "to_email": cfg["team_recipient"],
        "reply_to": _s(fields.get("work_email")) or cfg["team_recipient"],
        "subject": (
            f"New demo request {_s(fields.get('reference_id'))}: "
            f"{_s(fields.get('full_name')) or 'Unknown caller'} ({_s(fields.get('brokerage')) or 'not provided'})"
        ),
        "reference_id": _s(fields.get("reference_id")),
        "full_name": _s(fields.get("full_name")) or "Unknown caller",
        "work_email": _s(fields.get("work_email")) or "not provided",
        "whatsapp": _s(fields.get("whatsapp")) or "not provided",
        "brokerage": _s(fields.get("brokerage")) or "not provided",
        "agent_count": _s(fields.get("agent_count")),
        "role": _s(fields.get("role")),
        "interest": _interest_with_meeting(fields),
        "consent": "Yes" if fields.get("consent", True) else "No",
        "received_at": format_dubai_time(received_at),
        **_meeting_params(fields),
    }


def _confirm_params(fields: dict[str, Any]) -> dict[str, str]:
    cfg = _config()
    received_at = _s(fields.get("received_at")) or datetime.now(timezone.utc).isoformat()
    booked = bool(_s(fields.get("meeting_time_utc")))
    return {
        "to_email": _s(fields.get("work_email")),
        "reply_to": cfg["team_recipient"],
        "subject": (
            f"Your Flowcheq demo is booked ({_s(fields.get('reference_id'))})"
            if booked
            else f"We received your Flowcheq demo request ({_s(fields.get('reference_id'))})"
        ),
        "reference_id": _s(fields.get("reference_id")),
        "full_name": _s(fields.get("full_name")),
        "work_email": _s(fields.get("work_email")),
        "brokerage": _s(fields.get("brokerage")),
        "interest": _interest_with_meeting(fields),
        "received_at": format_dubai_time(received_at),
        **_meeting_params(fields),
    }


async def send_team_ticket(**fields: Any) -> dict[str, Any]:
    """Send the team ticket. Used for every enquiry, booked or not."""
    if not configured():
        logger.error("EmailJS team ticket not configured; missing: %s", ", ".join(_missing()))
        return {"ok": False, "team": False, "confirm": False, "error": "EmailJS is not configured"}
    ok = await _send_template(_config()["team_template"], _team_params(fields))
    return {"ok": ok, "team": ok, "confirm": False}


async def send_customer_confirmation(**fields: Any) -> dict[str, Any]:
    """Send the customer confirmation. Call only when a meeting was booked."""
    if not configured():
        logger.error("EmailJS confirmation not configured; missing: %s", ", ".join(_missing()))
        return {"ok": False, "team": False, "confirm": False, "error": "EmailJS is not configured"}
    if not _s(fields.get("work_email")):
        return {"ok": False, "team": False, "confirm": False, "error": "No customer email provided"}
    ok = await _send_template(_config()["confirm_template"], _confirm_params(fields))
    return {"ok": ok, "team": False, "confirm": ok}


async def send_call_summary(
    full_name: str,
    work_email: str,
    whatsapp: str,
    brokerage: str,
    interest: str,
    conversation_summary: str,
    reference_id: str = "",
) -> dict[str, bool]:
    return await send_team_ticket(
        full_name=full_name,
        work_email=work_email,
        whatsapp=whatsapp,
        brokerage=brokerage,
        interest=interest,
        reference_id=reference_id or "CALL",
        conversation_summary=conversation_summary,
        source="voice assistant (call summary)",
    )


async def send_confirmation_and_team(
    full_name: str,
    work_email: str,
    reference_id: str,
    meeting_time_utc: str = "",
    conversation_summary: str = "",
    **enquiry: Any,
) -> dict[str, Any]:
    """Back-compat wrapper: team ticket always, customer confirmation when a
    meeting_time_utc is present (or confirm_customer=True is passed)."""
    fields = {
        "full_name": full_name,
        "work_email": work_email,
        "reference_id": reference_id,
        "meeting_time_utc": meeting_time_utc,
        "conversation_summary": conversation_summary,
        **enquiry,
    }
    team = await send_team_ticket(**fields)
    confirm = {"ok": False, "confirm": False}
    if meeting_time_utc or enquiry.get("confirm_customer"):
        confirm = await send_customer_confirmation(**fields)
    return {
        "ok": bool(team.get("team") or confirm.get("confirm")),
        "team": bool(team.get("team")),
        "confirm": bool(confirm.get("confirm")),
        "error": team.get("error") or confirm.get("error"),
    }
