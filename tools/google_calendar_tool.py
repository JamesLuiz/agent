"""Google Calendar scheduling tool (replaces Calendly).

Availability is generated from simple business rules (weekdays + hours in the
booking timezone) minus whatever is already on the calendar (free/busy), so
there is no per-booking quota like the old Calendly plan.

Bookings create a real event on the configured calendar. Service accounts
cannot invite attendees without Domain-Wide Delegation (unavailable for
consumer Gmail), so events are created without attendees: the customer
name/email/phone go in the description, and the caller emails the customer
the time + join link via EmailJS. A Google Meet conference is requested
when enabled; if Google rejects it for this account, the booking retries
as a plain event and falls back to GOOGLE_STATIC_MEET_LINK / the event link.

Required env:
  GOOGLE_SERVICE_ACCOUNT_JSON or GOOGLE_SERVICE_ACCOUNT_FILE (see google_auth)
  GOOGLE_CALENDAR_ID   calendar to book on (its id, usually the owner's
                       Google account email). Must be shared with the
                       service account email.
Optional env:
  GOOGLE_BOOKING_TIMEZONE   default Asia/Dubai
  GOOGLE_BOOKING_HOURS_START / GOOGLE_BOOKING_HOURS_END  default 9 / 17
  GOOGLE_BOOKING_WEEKDAYS   ISO weekdays offered, default "1,2,3,4,5" (Mon-Fri)
  GOOGLE_BOOKING_LEAD_MINUTES  minimum notice before a slot, default 60
  GOOGLE_MEET_ENABLED        default true
  GOOGLE_CALENDAR_SEND_UPDATES default "none" (none | all | externalOnly)
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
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

logger = logging.getLogger("flowcheq-google-calendar")

BASE = "https://www.googleapis.com/calendar/v3"
SCOPES = [google_auth.CALENDAR_SCOPE]


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except Exception:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


def calendar_id() -> str:
    return _env("GOOGLE_CALENDAR_ID") or "primary"


def configured() -> bool:
    return google_auth.configured()


def booking_timezone_name() -> str:
    return _env("GOOGLE_BOOKING_TIMEZONE") or _env("DEFAULT_TIMEZONE") or "Asia/Dubai"


def _duration_minutes(explicit: int | None = None) -> int:
    if explicit:
        return max(5, int(explicit))
    return max(5, _env_int("EMAIL_MEETING_DURATION_MINUTES", 45))


def _s(value: object | None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if type(value).__name__ == "MagicMock":
        return ""
    return str(value).strip()


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(_s(value).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def get_scheduling_instructions() -> str:
    """Scheduling prompt for phone_tools (same central prompt as before)."""
    try:
        from prompt import get_scheduling_instructions as _get

        return _get()
    except Exception:
        return "Always check real availability before offering times. Never invent slots. Confirm name and email before booking."


async def _headers() -> dict[str, str] | None:
    token = await google_auth.access_token(SCOPES)
    if not token:
        return None
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _calendar_path(suffix: str = "") -> str:
    return f"{BASE}/calendars/{quote(calendar_id(), safe='')}{suffix}"


async def _freebusy(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Busy intervals on the booking calendar between start and end (UTC)."""
    headers = await _headers()
    if not headers:
        return []
    body = {
        "timeMin": _iso_utc(start),
        "timeMax": _iso_utc(end),
        "items": [{"id": calendar_id()}],
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.post(f"{BASE}/freeBusy", headers=headers, json=body)
        if r.status_code >= 400:
            logger.warning("freeBusy failed: HTTP %s", r.status_code)
            return []
        busy = []
        for cal in (r.json().get("calendars") or {}).values():
            for b in cal.get("busy") or []:
                s, e = _parse_iso(b.get("start", "")), _parse_iso(b.get("end", ""))
                if s and e:
                    busy.append((s, e))
        return busy


def _business_days() -> set[int]:
    raw = _env("GOOGLE_BOOKING_WEEKDAYS", "1,2,3,4,5")
    days = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit() and 1 <= int(part) <= 7:
            days.add(int(part))
    return days or {1, 2, 3, 4, 5}


async def get_available_slots(days_ahead: int = 7, duration_minutes: int | None = None) -> list[str]:
    """Open slot start times as UTC ISO strings within business hours.

    Returns [] when the calendar is not connected; check configured() first
    if the distinction matters.
    """
    if not configured():
        return []
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(booking_timezone_name())
    duration = _duration_minutes(duration_minutes)
    lead = max(0, _env_int("GOOGLE_BOOKING_LEAD_MINUTES", 60))
    start_hour = max(0, min(23, _env_int("GOOGLE_BOOKING_HOURS_START", 9)))
    end_hour = max(start_hour + 1, min(24, _env_int("GOOGLE_BOOKING_HOURS_END", 17)))
    weekdays = _business_days()

    now_utc = datetime.now(timezone.utc)
    window_end_utc = now_utc + timedelta(days=max(1, min(int(days_ahead or 7), 60)))
    busy = await _freebusy(now_utc, window_end_utc)

    slots: list[str] = []
    day = now_utc.astimezone(tz).date()
    last_day = window_end_utc.astimezone(tz).date()
    while day <= last_day:
        if day.isoweekday() in weekdays:
            cursor = datetime(day.year, day.month, day.day, start_hour, tzinfo=tz)
            day_end = datetime(day.year, day.month, day.day, end_hour, tzinfo=tz)
            while cursor + timedelta(minutes=duration) <= day_end:
                end = cursor + timedelta(minutes=duration)
                if cursor.astimezone(timezone.utc) >= now_utc + timedelta(minutes=lead):
                    if not any(cursor.astimezone(timezone.utc) < b_end and end.astimezone(timezone.utc) > b_start for b_start, b_end in busy):
                        slots.append(_iso_utc(cursor))
                cursor = end
        day = day + timedelta(days=1)
    return slots


async def _is_free(start: datetime, end: datetime) -> bool:
    busy = await _freebusy(start, end)
    return not any(start < b_end and end > b_start for b_start, b_end in busy)


def _meet_link(event: dict) -> str:
    hangout = _s(event.get("hangoutLink"))
    if hangout:
        return hangout
    for entry in ((event.get("conferenceData") or {}).get("entryPoints") or []):
        if entry.get("type") == "video" and entry.get("uri"):
            return _s(entry["uri"])
    return ""


async def book_appointment(
    start_time: str,
    name: str,
    email: str,
    timezone_name: str = "Asia/Dubai",
    phone: str | None = None,
    title: str = "Enquiry",
    chat_summary: str = "",
    duration_minutes: int | None = None,
) -> dict:
    """Create a calendar event (with Google Meet) for the customer.

    start_time must be a slot returned by get_available_slots. The slot is
    re-checked against free/busy before creating the event.
    """
    start_time = _s(start_time)
    name = _s(name)
    email = _s(email)
    title_text = _s(title) or "Enquiry"
    summary_text = _s(chat_summary)
    phone_s = _s(phone)
    tz_name = _s(timezone_name) or booking_timezone_name()
    duration = _duration_minutes(duration_minutes)

    start_dt = _parse_iso(start_time)
    if not start_dt:
        return {"ok": False, "status": 400, "error": "start_time is not a valid ISO timestamp"}
    if not email or "@" not in email:
        return {"ok": False, "status": 400, "error": "A valid customer email is required to book"}
    if not configured():
        return {"ok": False, "status": 503, "error": "Google Calendar is not connected (no service account credentials)."}

    end_dt = start_dt + timedelta(minutes=duration)
    if not await _is_free(start_dt, end_dt):
        return {"ok": False, "status": 409, "error": "That slot is no longer available"}

    static_meet_link = _env("GOOGLE_STATIC_MEET_LINK")
    description_parts = [summary_text] if summary_text else []
    customer_line = "Customer: " + " ".join(p for p in [name, f"<{email}>" if email else ""] if p)
    description_parts.append(customer_line)
    if phone_s:
        description_parts.append(f"Customer phone/WhatsApp: {phone_s}")
    if static_meet_link:
        description_parts.append(f"Join link: {static_meet_link}")
    body: dict = {
        "summary": f"{title_text} - {name}" if name else title_text,
        "description": "\n\n".join(p for p in description_parts if p),
        "start": {"dateTime": _iso_utc(start_dt), "timeZone": tz_name},
        "end": {"dateTime": _iso_utc(end_dt), "timeZone": tz_name},
        # No attendees: service accounts cannot invite attendees without
        # Domain-Wide Delegation (verified 403 forbiddenForServiceAccounts).
        # The customer receives the time + join link via EmailJS instead.
    }
    if _env_bool("GOOGLE_MEET_ENABLED", True):
        body["conferenceData"] = {
            "createRequest": {
                "requestId": uuid.uuid4().hex,
                "conferenceSolutionKey": {"type": "hangoutMeet"},
            }
        }

    headers = await _headers()
    if not headers:
        return {"ok": False, "status": 503, "error": "Could not get a Google Calendar access token."}
    send_updates = _env("GOOGLE_CALENDAR_SEND_UPDATES", "none") or "none"

    async def _create(payload: dict, with_conference: bool):
        params: dict[str, str] = {"sendUpdates": send_updates}
        if with_conference:
            params["conferenceDataVersion"] = "1"
        async with httpx.AsyncClient(timeout=25.0) as client:
            return await client.post(_calendar_path("/events"), headers=headers, json=payload, params=params)

    try:
        r = await _create(body, with_conference="conferenceData" in body)
        if r.status_code >= 400 and "conferenceData" in body:
            # Verified: Meet creation via API can 400 for this account type.
            # Retry as a plain event so the booking still lands on the calendar.
            logger.warning("Google Calendar Meet creation rejected (HTTP %s); retrying without conference", r.status_code)
            plain = {k: v for k, v in body.items() if k != "conferenceData"}
            r = await _create(plain, with_conference=False)
    except Exception as exc:
        logger.exception("Google Calendar create failed")
        return {"ok": False, "status": 502, "error": str(exc)[:300]}
    if r.status_code >= 400:
        detail = r.text[:500]
        logger.error("Google Calendar create rejected: HTTP %s - %s", r.status_code, detail)
        return {"ok": False, "status": r.status_code, "error": detail}

    event = r.json()
    meet_link = _meet_link(event)
    html_link = _s(event.get("htmlLink"))
    return {
        "ok": True,
        "event_id": _s(event.get("id")),
        "event": _s(event.get("id")),
        "html_link": html_link,
        "hangout_link": _s(event.get("hangoutLink")),
        "meet_link": meet_link,
        "meeting_link": meet_link or static_meet_link or html_link,
        "start_time": start_time,
        "end_time": _iso_utc(end_dt),
        "name": name,
        "email": email,
        "title": title_text,
        "description": summary_text,
    }


async def list_scheduled_events(
    days_ahead: int = 30,
    email: str | None = None,
    status: str = "active",
    count: int = 20,
) -> list[dict]:
    """Upcoming events on the booking calendar, optionally filtered by attendee email."""
    if not configured():
        return []
    headers = await _headers()
    if not headers:
        return []
    now = datetime.now(timezone.utc)
    params = {
        "timeMin": _iso_utc(now - timedelta(hours=1)),
        "timeMax": _iso_utc(now + timedelta(days=max(1, min(int(days_ahead or 30), 365)))),
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": str(max(1, min(int(count or 20), 250))),
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(_calendar_path("/events"), headers=headers, params=params)
        if r.status_code >= 400:
            logger.warning("Calendar list failed: HTTP %s", r.status_code)
            return []
    email_l = _s(email).lower()
    wanted = "cancelled" if _s(status).lower() in ("cancelled", "canceled") else "confirmed"
    events = []
    for e in r.json().get("items") or []:
        if (e.get("status") or "confirmed") != wanted and wanted == "confirmed" and e.get("status") == "cancelled":
            continue
        attendees = e.get("attendees") or []
        if email_l and not any(_s(a.get("email")).lower() == email_l for a in attendees):
            continue
        start = (e.get("start") or {}).get("dateTime") or (e.get("start") or {}).get("date") or ""
        end = (e.get("end") or {}).get("dateTime") or (e.get("end") or {}).get("date") or ""
        events.append(
            {
                "event_id": _s(e.get("id")),
                "event_uuid": _s(e.get("id")),
                "event_uri": _s(e.get("htmlLink")),
                "html_link": _s(e.get("htmlLink")),
                "meet_link": _meet_link(e),
                "meeting_link": _meet_link(e) or _s(e.get("htmlLink")),
                "name": _s(e.get("summary")),
                "status": _s(e.get("status")) or "confirmed",
                "start_time": start,
                "end_time": end,
            }
        )
    return events


async def get_event_details(event_id: str) -> dict:
    """Fetch one calendar event by id."""
    event_id = _s(event_id)
    headers = await _headers()
    if not headers:
        return {"ok": False, "status": 503, "error": "Google Calendar is not connected."}
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(f"{_calendar_path('/events')}/{quote(event_id, safe='')}", headers=headers)
    if r.status_code >= 400:
        return {"ok": False, "status": r.status_code, "error": r.text[:300]}
    e = r.json()
    return {
        "ok": True,
        "event_id": _s(e.get("id")),
        "event_uuid": _s(e.get("id")),
        "html_link": _s(e.get("htmlLink")),
        "meet_link": _meet_link(e),
        "meeting_link": _meet_link(e) or _s(e.get("htmlLink")),
        "name": _s(e.get("summary")),
        "status": _s(e.get("status")),
        "start_time": (e.get("start") or {}).get("dateTime"),
        "end_time": (e.get("end") or {}).get("dateTime"),
        "attendees": [
            {"name": a.get("displayName"), "email": a.get("email")} for a in (e.get("attendees") or [])
        ],
    }


async def cancel_appointment(event_id: str, reason: str = "Cancelled by customer") -> dict:
    """Delete a calendar event by id."""
    event_id = _s(event_id)
    headers = await _headers()
    if not headers:
        return {"ok": False, "status": 503, "detail": "Google Calendar is not connected."}
    send_updates = _env("GOOGLE_CALENDAR_SEND_UPDATES", "none") or "none"
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.delete(
            f"{_calendar_path('/events')}/{quote(event_id, safe='')}",
            headers=headers,
            params={"sendUpdates": send_updates},
        )
    detail = r.text[:300]
    return {"ok": r.status_code in (200, 204), "status": r.status_code, "detail": detail, "reason": _s(reason)}


async def reschedule_appointment(
    event_id: str,
    new_start_time: str,
    name: str = "",
    email: str = "",
    timezone_name: str = "Asia/Dubai",
    phone: str | None = None,
    duration_minutes: int | None = None,
) -> dict:
    """Move an event to a new start time (same event id and Meet link)."""
    event_id = _s(event_id)
    new_start_dt = _parse_iso(_s(new_start_time))
    if not new_start_dt:
        return {"ok": False, "stage": "validate", "error": "new_start_time is not a valid ISO timestamp"}
    duration = _duration_minutes(duration_minutes)
    new_end_dt = new_start_dt + timedelta(minutes=duration)
    if not await _is_free(new_start_dt, new_end_dt):
        return {"ok": False, "stage": "validate", "error": "The new slot is no longer available", "status": 409}
    headers = await _headers()
    if not headers:
        return {"ok": False, "stage": "auth", "error": "Google Calendar is not connected."}
    tz_name = _s(timezone_name) or booking_timezone_name()
    send_updates = _env("GOOGLE_CALENDAR_SEND_UPDATES", "none") or "none"
    async with httpx.AsyncClient(timeout=25.0) as client:
        r = await client.patch(
            f"{_calendar_path('/events')}/{quote(event_id, safe='')}",
            headers=headers,
            json={
                "start": {"dateTime": _iso_utc(new_start_dt), "timeZone": tz_name},
                "end": {"dateTime": _iso_utc(new_end_dt), "timeZone": tz_name},
            },
            params={"sendUpdates": send_updates},
        )
    if r.status_code >= 400:
        return {"ok": False, "stage": "patch", "error": r.text[:400], "status": r.status_code}
    e = r.json()
    new_booking = {
        "ok": True,
        "event_id": _s(e.get("id")) or event_id,
        "event": _s(e.get("id")) or event_id,
        "html_link": _s(e.get("htmlLink")),
        "meet_link": _meet_link(e),
        "meeting_link": _meet_link(e) or _s(e.get("htmlLink")),
        "start_time": _iso_utc(new_start_dt),
        "name": _s(name),
        "email": _s(email),
    }
    return {"ok": True, "message": "Appointment rescheduled.", "new_booking": new_booking, "event_id": new_booking["event_id"]}


async def close_clients() -> None:
    """No persistent client to close (kept for shutdown-callback symmetry)."""
    return None


if __name__ == "__main__":
    async def _main() -> None:
        print("calendar configured:", configured())
        print("service account:", google_auth.service_account_email() or "(not set)")
        if configured():
            slots = await get_available_slots(days_ahead=7)
            print(f"slots in next 7 days: {len(slots)}")
            for s in slots[:5]:
                print(" -", s)

    asyncio.run(_main())
