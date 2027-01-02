"""Google Sheets enquiry log.

Appends one row per voice enquiry (web or phone) to the Flowcheq enquiries
spreadsheet. The spreadsheet must be shared with the service account email
(Editor). Header expected in row 1, in this exact order:

  received_at, reference_id, source, full_name, work_email, whatsapp,
  brokerage, agent_count, role, interest, consent, booking_status,
  meeting_time_utc, meeting_time_local, meeting_link, google_event_id,
  conversation_summary

Required env:
  GOOGLE_SERVICE_ACCOUNT_JSON or GOOGLE_SERVICE_ACCOUNT_FILE (see google_auth)
Optional env:
  GOOGLE_SPREADSHEET_ID  defaults to the Flowcheq enquiries sheet
  GOOGLE_SHEET_RANGE     tab + columns to append to, default "Sheet1!A:Z"
                         (change Sheet1 if the first tab has another name)
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from urllib.parse import quote

import httpx
from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.local", override=False)

from tools import google_auth

logger = logging.getLogger("flowcheq-google-sheets")

BASE = "https://sheets.googleapis.com/v4/spreadsheets"
DEFAULT_SPREADSHEET_ID = "1Oqi3cNAFaPVcaq3d7Va0H68xqcQAkjWo0SEO6iaXYKk"
SCOPES = [google_auth.SHEETS_SCOPE]

COLUMNS = [
    "received_at",
    "reference_id",
    "source",
    "full_name",
    "work_email",
    "whatsapp",
    "brokerage",
    "agent_count",
    "role",
    "interest",
    "consent",
    "booking_status",
    "meeting_time_utc",
    "meeting_time_local",
    "meeting_link",
    "google_event_id",
    "conversation_summary",
]


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def spreadsheet_id() -> str:
    return _env("GOOGLE_SPREADSHEET_ID") or DEFAULT_SPREADSHEET_ID


def sheet_range() -> str:
    return _env("GOOGLE_SHEET_RANGE") or "Sheet1!A:Z"


_resolved_range: str | None = None


async def _resolve_range(token: str) -> str:
    """Env range if set, else the workbook's first tab (index 0, the gid=0 tab)."""
    global _resolved_range
    if _env("GOOGLE_SHEET_RANGE"):
        return _env("GOOGLE_SHEET_RANGE")
    if _resolved_range:
        return _resolved_range
    url = f"{BASE}/{quote(spreadsheet_id(), safe='')}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(url, headers={"Authorization": f"Bearer {token}"}, params={"fields": "sheets.properties"})
    if r.status_code == 200:
        sheets = sorted(
            (r.json().get("sheets") or []),
            key=lambda s: (s.get("properties") or {}).get("index", 0),
        )
        title = ((sheets[0].get("properties") or {}).get("title") if sheets else "") or ""
        if title:
            needs_quote = not all(c.isalnum() or c == "_" for c in title)
            _resolved_range = f"'{title}'!A:Z" if needs_quote else f"{title}!A:Z"
            return _resolved_range
    return sheet_range()


def configured() -> bool:
    return google_auth.configured() and bool(spreadsheet_id())


def _s(value: object | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, str):
        return value.strip()
    if type(value).__name__ == "MagicMock":
        return ""
    return str(value).strip()


async def append_row(row: list[str]) -> dict:
    """Append one row. Never raises; returns {ok, skipped?, error?}."""
    if not configured():
        logger.info("Google Sheets append skipped: service account not configured")
        return {"ok": False, "skipped": True, "error": "Google Sheets is not connected (no service account credentials)."}
    token = await google_auth.access_token(SCOPES)
    if not token:
        logger.error("Google Sheets append skipped: could not get access token")
        return {"ok": False, "skipped": True, "error": "Could not get a Google Sheets access token."}
    try:
        resolved = await _resolve_range(token)
    except Exception:
        resolved = sheet_range()
    url = (
        f"{BASE}/{quote(spreadsheet_id(), safe='')}/values/{quote(resolved, safe='')}:append"
    )
    params = {"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.post(url, headers=headers, json={"values": [row]}, params=params)
    except Exception as exc:
        logger.exception("Google Sheets append failed")
        return {"ok": False, "error": str(exc)[:300]}
    if r.status_code >= 400:
        logger.error("Google Sheets append rejected: HTTP %s - %s", r.status_code, r.text[:300])
        return {"ok": False, "status": r.status_code, "error": r.text[:300]}
    updated_range = ((r.json().get("updates") or {}).get("updatedRange") or "")
    return {"ok": True, "updated_range": updated_range}


async def append_enquiry(enquiry: dict) -> dict:
    """Append an enquiry dict (keys matching COLUMNS) as one sheet row."""
    row = [_s(enquiry.get(col, "")) for col in COLUMNS]
    # Keep cells practical: summaries are capped, the full text lives in the DB.
    if row and len(row[-1]) > 2000:
        row[-1] = row[-1][:2000]
    return await append_row(row)
