"""Legacy site-posted voice lead delivery + enum normalizers.

The agent now emails directly via tools/emailjs_tool.py (the same EmailJS
templates) for both website and phone calls, and its _normalize_* helpers
below are reused for that path. This module is kept only so the Flowcheq
site endpoint POST /api/voice-leads remains usable; the agent no longer
posts bookings to it.

Required env:
    AGENT_WEBHOOK_SECRET        Shared secret with the Flowcheq site API.
Optional env:
    FLOWCHEQ_VOICE_LEADS_URL    Override the site endpoint (local testing).
"""

from __future__ import annotations

import logging
import os
import re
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

logger = logging.getLogger("flowcheq-voice-lead-email")

DEFAULT_VOICE_LEADS_URL = "https://www.flowcheq.com/api/voice-leads"

# Values must match the enquiry schema on the Flowcheq site
# (Dubai-estate src/lib/validation.ts). The agent works in code-owned
# structure here: spoken variants are normalized before posting, and
# anything unrecognized falls back to the safest option.
AGENT_COUNT_OPTIONS = ["1-5", "6-15", "16-30", "31-50", "50+"]
ROLE_OPTIONS = [
    "Owner / Managing Director",
    "Sales Director",
    "Operations / Admin",
    "Agent",
    "Other",
]
INTEREST_OPTIONS = [
    "Real estate lead handling",
    "Viewings and property matching",
    "CRM and reporting",
    "E-commerce support",
    "Professional services intake",
    "Something else",
]


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _normalize_agent_count(raw: str) -> str:
    text = (raw or "").strip()
    if text.lower() in ("", "not provided", "declined", "unknown", "n/a", "none"):
        # Explicitly declined / not collected: record honestly, never guess a bracket.
        return "Not provided"
    if text in AGENT_COUNT_OPTIONS:
        return text
    lowered = text.lower().replace(" ", "")
    spoken = {
        "1to5": "1-5",
        "6to15": "6-15",
        "16to30": "16-30",
        "31to50": "31-50",
        "50plus": "50+",
        "morethan50": "50+",
    }
    compact = re.sub(r"[^0-9a-z+]", "", lowered)
    if compact in spoken:
        return spoken[compact]
    if "50" in compact and "+" in text:
        return "50+"
    match = re.search(r"(\d+)\s*(?:-|to)\s*(\d+)", text)
    if match:
        candidate = f"{match.group(1)}-{match.group(2)}"
        if candidate in AGENT_COUNT_OPTIONS:
            return candidate
    return "Not provided"


def _normalize_role(raw: str) -> str:
    text = (raw or "").strip()
    if text.lower() in ("", "not provided", "declined", "unknown", "n/a", "none"):
        return "Not provided"
    if text in ROLE_OPTIONS:
        return text
    lowered = text.lower()
    if "owner" in lowered or "managing director" in lowered or "director" in lowered and "sales" not in lowered:
        return "Owner / Managing Director"
    if "sales" in lowered:
        return "Sales Director"
    if "operation" in lowered or "admin" in lowered:
        return "Operations / Admin"
    if "agent" in lowered:
        return "Agent"
    return "Other"


def _normalize_interest(raw: str) -> str:
    text = (raw or "").strip()
    if text.lower() in ("", "not provided", "declined", "unknown", "n/a", "none"):
        return "Not provided"
    if text in INTEREST_OPTIONS:
        return text
    lowered = text.lower()
    keyword_map = [
        (("lead", "enquir", "inquir", "whatsapp", "respond"), "Real estate lead handling"),
        (("viewing", "matching", "property", "properties"), "Viewings and property matching"),
        (("crm", "report", "pipeline", "database"), "CRM and reporting"),
        (("e-commerce", "ecommerce", "shop", "store"), "E-commerce support"),
        (("professional", "service", "intake"), "Professional services intake"),
    ]
    for keywords, option in keyword_map:
        if any(word in lowered for word in keywords):
            return option
    return "Something else"


async def send_voice_lead(
    *,
    full_name: str,
    work_email: str,
    whatsapp: str,
    brokerage: str,
    agent_count: str,
    role: str,
    interest: str,
    consent: bool = True,
    booking: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Post a qualified website voice lead to the Flowcheq site for EmailJS delivery.

    Returns a compact result dict. Never logs the shared secret or the
    visitor's email, phone, or brokerage.
    """
    secret = _env("AGENT_WEBHOOK_SECRET")
    if not secret:
        logger.error("AGENT_WEBHOOK_SECRET is not set; voice lead email skipped")
        return {"ok": False, "error": "Voice lead email is not configured on the agent."}

    url = _env("FLOWCHEQ_VOICE_LEADS_URL") or DEFAULT_VOICE_LEADS_URL
    payload: dict[str, Any] = {
        "fullName": (full_name or "").strip(),
        "workEmail": (work_email or "").strip(),
        "whatsapp": (whatsapp or "").strip(),
        "brokerage": (brokerage or "").strip() or "Not provided",
        "agentCount": _normalize_agent_count(agent_count),
        "role": _normalize_role(role),
        "interest": _normalize_interest(interest),
        "consent": bool(consent),
        "website": "",
    }
    if booking:
        payload["booking"] = booking

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                url,
                json=payload,
                headers={"X-Agent-Secret": secret, "Content-Type": "application/json"},
            )
    except Exception as exc:  # network, timeout, DNS
        logger.warning("Voice lead post failed: %s", type(exc).__name__)
        return {"ok": False, "error": "Could not reach the email service."}

    try:
        data = response.json()
    except Exception:
        data = {}

    if response.status_code == 201 and isinstance(data, dict) and data.get("accepted"):
        logger.info(
            "Voice lead delivered (ref=%s, meeting_booked=%s)",
            data.get("referenceId"),
            bool(data.get("meetingBooked")),
        )
        return {
            "ok": True,
            "reference_id": data.get("referenceId"),
            "confirmation_sent": bool(data.get("confirmationSent")),
            "meeting_booked": bool(data.get("meetingBooked")),
        }

    detail = ""
    if isinstance(data, dict):
        detail = str(data.get("message") or "")[:200]
        if data.get("fieldErrors"):
            detail = f"{detail} Fields: {str(data.get('fieldErrors'))[:200]}".strip()
    logger.warning("Voice lead rejected with status %s", response.status_code)
    return {
        "ok": False,
        "status": response.status_code,
        "error": detail or f"Email service responded {response.status_code}.",
    }
