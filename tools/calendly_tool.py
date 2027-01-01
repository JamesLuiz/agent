"""Calendly scheduling tool (Tool 1).

Supports:
- listing active event types
- fetching open slots (no overlap possible; Calendly only returns available times)
- booking an invitee directly (no redirect)
- listing scheduled events (read)
- getting event details
- rescheduling (book new slot, then cancel old event)
- cancelling a scheduled event

Notes:
- Calendly Scheduling API requires a paid Calendly plan.
- Availability range is max 31 days. Times are UTC with a trailing Z.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import ssl

_SSL_CONTEXT = ssl.create_default_context()
from dotenv import load_dotenv

# Allow running as: python tools/calendly_tool.py  (from project root)
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.local", override=False)

BASE = "https://api.calendly.com"


# One HTTP client per event loop, so tool calls reuse the TLS connection
# (a fresh client per call added several hundred milliseconds per Calendly call).
_clients: dict[int, httpx.AsyncClient] = {}
_me_email: str | None = None


def _client() -> httpx.AsyncClient:
    key = id(asyncio.get_running_loop())
    client = _clients.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=20.0, verify=_SSL_CONTEXT)
        _clients[key] = client
    return client


class _SharedClient:
    async def __aenter__(self) -> httpx.AsyncClient:
        return _client()

    async def __aexit__(self, *exc_info: object) -> None:
        return None


def _shared_client() -> _SharedClient:
    return _SharedClient()


async def close_clients() -> None:
    """Close the cached client for the current loop (call on session shutdown)."""
    try:
        key = id(asyncio.get_running_loop())
    except RuntimeError:
        return
    client = _clients.pop(key, None)
    if client is not None and not client.is_closed:
        try:
            await client.aclose()
        except Exception:
            pass


def get_scheduling_instructions() -> str:
    """Return the scheduling prompt/instructions from the central prompts module."""
    try:
        from prompt import get_scheduling_instructions as _get
        return _get()
    except Exception:
        return "Always check real availability before offering times. Never invent slots. Confirm name and email before booking."


def _headers() -> dict[str, str]:
    token = os.environ.get("CALENDLY_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "CALENDLY_TOKEN is not set. Add it to .env.local "
            "(Calendly -> Integrations -> API & Webhooks)."
        )
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def _event_type() -> str:
    uri = os.environ.get("CALENDLY_EVENT_TYPE_URI", "").strip()
    if not uri:
        raise RuntimeError(
            "CALENDLY_EVENT_TYPE_URI is not set. Add it to .env.local "
            "(run this tool to list event types, then copy the URI)."
        )
    return uri


def _iso(dt: datetime) -> str:
    """Format as UTC ISO string Calendly expects (trailing Z)."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def _extract_uuid(value: str) -> str:
    """Accept a full Calendly URI or a raw UUID and return the UUID."""
    return value.rstrip("/").split("/")[-1]


async def _current_user_uri(client: httpx.AsyncClient) -> str:
    me_resp = await client.get(f"{BASE}/users/me", headers=_headers())
    me_resp.raise_for_status()
    return me_resp.json()["resource"]["uri"]


async def get_current_user_email() -> str:
    """Email of the Calendly account owner (used as the default email recipient)."""
    global _me_email
    if _me_email:
        return _me_email
    async with _shared_client() as c:
        r = await c.get(f"{BASE}/users/me", headers=_headers())
        r.raise_for_status()
        email = (r.json().get("resource") or {}).get("email") or ""
        if email:
            _me_email = email
        return email


async def list_event_types() -> list[dict]:
    """Return active event types for the authenticated user."""
    async with _shared_client() as c:
        me = await _current_user_uri(c)
        r = await c.get(
            f"{BASE}/event_types",
            headers=_headers(),
            params={"user": me, "active": "true"},
        )
        r.raise_for_status()
        return [
            {
                "name": e["name"],
                "uri": e["uri"],
                "duration": e["duration"],
                "scheduling_url": e.get("scheduling_url"),
            }
            for e in r.json()["collection"]
        ]


async def get_available_slots(
    days_ahead: int = 7,
    event_type: str | None = None,
) -> list[str]:
    """Return open slots as UTC ISO strings.

    Only available slots are returned, so picking from this list avoids overlaps.
    Calendly availability API accepts a max 31-day window per request; this
    function chunks larger ranges automatically.
    """
    days_ahead = max(1, min(days_ahead, 60))
    start = datetime.now(timezone.utc) + timedelta(minutes=5)
    final_end = start + timedelta(days=days_ahead)
    slots: list[str] = []
    seen: set[str] = set()

    async with _shared_client() as c:
        window_start = start
        while window_start < final_end:
            window_end = min(window_start + timedelta(days=31), final_end)
            r = await c.get(
                f"{BASE}/event_type_available_times",
                headers=_headers(),
                params={
                    "event_type": event_type or _event_type(),
                    "start_time": _iso(window_start),
                    "end_time": _iso(window_end),
                },
            )
            r.raise_for_status()
            for s in r.json().get("collection", []):
                if s.get("status") == "available":
                    st = s["start_time"]
                    if st not in seen:
                        seen.add(st)
                        slots.append(st)
            # Move forward; overlap by 0 (end is exclusive enough in practice)
            window_start = window_end
    return slots

async def _fetch_event_type_resource(client: httpx.AsyncClient, event_type_uri: str) -> dict:
    """Fetch the event type once and reuse it for location + custom questions."""
    try:
        et_uuid = _extract_uuid(event_type_uri)
        r = await client.get(f"{BASE}/event_types/{et_uuid}", headers=_headers())
        if r.status_code < 400:
            return r.json().get("resource") or {}
    except Exception:
        pass
    return {}


def _pick_location_kind(data: dict) -> str | None:
    locations = (data or {}).get("locations") or []
    kinds = [
        loc.get("kind")
        for loc in locations
        if isinstance(loc, dict) and loc.get("kind")
    ]
    # Prefer google_conference, then zoom, then the first configured location.
    for preferred in (
        "google_conference",
        "zoom_conference",
        "microsoft_teams_conference",
        "webex_conference",
    ):
        if preferred in kinds:
            return preferred
    if kinds:
        return kinds[0]
    loc = (data or {}).get("location")
    if isinstance(loc, dict) and loc.get("kind"):
        return loc["kind"]
    return None


async def _resolve_location_kind(
    client: httpx.AsyncClient,
    event_type_uri: str,
    explicit: str | None = None,
    resource: dict | None = None,
) -> str | None:
    """Pick a location kind the event type accepts."""
    if explicit:
        return explicit.strip()
    env_kind = os.environ.get("CALENDLY_LOCATION_KIND", "").strip()
    if env_kind:
        return env_kind
    data = resource if resource is not None else await _fetch_event_type_resource(client, event_type_uri)
    # Safe default for common Calendly setups.
    return _pick_location_kind(data) or "google_conference"


def _s(val: object | None) -> str:
    """Coerce tool inputs to plain strings (guards against non-JSON-serializable types)."""
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    # Handle MagicMock or other unexpected objects from tool runtimes.
    if type(val).__name__ == "MagicMock":
        return ""
    return str(val).strip()


async def book_appointment(
    start_time: str,
    name: str,
    email: str,
    timezone_name: str = "Asia/Dubai",
    phone: str | None = None,
    event_type: str | None = None,
    location_kind: str | None = None,
    title: str = "Enquiry",
    chat_summary: str = "",
) -> dict:
    """Book an appointment. start_time must be a slot returned by get_available_slots.

    title/chat_summary are attached to the Calendly invitee as a question answer
    (Calendly event name/description are event-type-level and cannot be set per booking via API).
    """
    start_time = _s(start_time)
    name = _s(name)
    email = _s(email)
    timezone_name = _s(timezone_name) or "Asia/Dubai"
    phone_s = _s(phone)
    event_type_uri = _s(event_type) or _event_type()
    location_kind = _s(location_kind) or None
    title_text = _s(title) or "Enquiry"
    summary_text = _s(chat_summary)

    try:
        available = await get_available_slots(days_ahead=60, event_type=event_type_uri)
        if start_time not in available:
            logger = logging.getLogger("calendly")
            logger.error(
                "Rejected booking because start_time is not in Calendly availability: %s",
                start_time,
            )
            return {
                "ok": False,
                "status": 409,
                "error": "start_time is not an available slot returned by check_availability",
            }
    except Exception as exc:
        logger = logging.getLogger("calendly")
        logger.exception("Could not validate Calendly availability before booking")
        return {"ok": False, "status": 502, "error": str(exc)[:300]}

    body: dict = {
        "event_type": event_type_uri,
        "start_time": start_time,
        "invitee": {
            "name": name,
            "email": email,
            "timezone": timezone_name,
        },
    }
    if phone_s:
        # Calendly uses text_reminder_number for SMS reminders; E.164 recommended.
        body["invitee"]["text_reminder_number"] = phone_s

    # Build the per-booking enquiry/summary payload for Calendly invitee Q&A.
    answer = f"Enquiry: {title_text}"
    if summary_text:
        answer += f"\n\nConversation summary: {summary_text}"

    async with _shared_client() as c:
        # One event-type fetch supplies both the accepted location kind and
        # the custom question used to carry the enquiry + chat summary.
        et_resource = await _fetch_event_type_resource(c, event_type_uri)
        kind = await _resolve_location_kind(
            c, event_type_uri, explicit=location_kind, resource=et_resource
        )
        if kind:
            body["location"] = {"kind": kind}

        questions = (et_resource or {}).get("custom_questions") or []

        target = None
        for q in questions:
            if not isinstance(q, dict) or not q.get("enabled", True):
                continue
            qname = (_s(q.get("name")) or "").lower()
            if "prepare" in qname or "anything" in qname or "share" in qname:
                target = q
                break
        if target is None:
            for q in questions:
                if isinstance(q, dict) and q.get("enabled", True):
                    target = q
                    break

        if target:
            body["questions_and_answers"] = [{
                "question": _s(target.get("name")) or "Please share anything that will help prepare for our meeting.",
                "answer": answer,
                "position": int(target.get("position") or 0),
            }]
        else:
            # Fallback for event types with no custom questions configured.
            body["questions_and_answers"] = [{
                "question": "Please share anything that will help prepare for our meeting.",
                "answer": answer,
                "position": 0,
            }]

        r = await c.post(f"{BASE}/invitees", headers=_headers(), json=body)
        if r.status_code >= 400:
            # Retry once without Q&A if the event type rejects the question payload.
            body_no_qa = dict(body)
            body_no_qa.pop("questions_and_answers", None)
            r2 = await c.post(f"{BASE}/invitees", headers=_headers(), json=body_no_qa)
            if r2.status_code >= 400:
                detail = r2.text
                try:
                    detail = r2.json()
                except Exception:
                    pass
                return {"ok": False, "status": r2.status_code, "error": detail}
            res = r2.json()["resource"]
            return {
                "ok": True,
                "event": res.get("event"),
                "invitee_uri": res.get("uri"),
                "cancel_url": res.get("cancel_url"),
                "reschedule_url": res.get("reschedule_url"),
                "start_time": start_time,
                "name": name,
                "email": email,
                "title": title_text,
                "description": summary_text,
                "warning": "Booked but could not attach enquiry/summary as Calendly question answer.",
            }

        res = r.json()["resource"]
        return {
            "ok": True,
            "event": res.get("event"),
            "invitee_uri": res.get("uri"),
            "cancel_url": res.get("cancel_url"),
            "reschedule_url": res.get("reschedule_url"),
            "start_time": start_time,
            "name": name,
            "email": email,
            "title": title_text,
            "description": summary_text,
            "questions_and_answers": res.get("questions_and_answers"),
        }


async def list_scheduled_events(
    days_ahead: int = 30,
    email: str | None = None,
    status: str = "active",
    count: int = 20,
) -> list[dict]:
    """List scheduled events for the authenticated user.

    status: "active" or "canceled"
    email: optional invitee email filter
    """
    days_ahead = max(1, min(days_ahead, 365))
    min_start = datetime.now(timezone.utc) - timedelta(hours=1)
    max_start = min_start + timedelta(days=days_ahead)

    params: dict = {
        "status": status,
        "min_start_time": _iso(min_start),
        "max_start_time": _iso(max_start),
        "count": max(1, min(count, 100)),
        "sort": "start_time:asc",
    }
    if email:
        params["invitee_email"] = email

    async with _shared_client() as c:
        me = await _current_user_uri(c)
        params["user"] = me
        r = await c.get(f"{BASE}/scheduled_events", headers=_headers(), params=params)
        r.raise_for_status()
        events = []
        for e in r.json().get("collection", []):
            events.append(
                {
                    "event_uuid": _extract_uuid(e.get("uri", "")),
                    "event_uri": e.get("uri"),
                    "name": e.get("name"),
                    "status": e.get("status"),
                    "start_time": e.get("start_time"),
                    "end_time": e.get("end_time"),
                    "location": (e.get("location") or {}).get("type"),
                }
            )
        return events


async def get_event_details(event_uuid_or_uri: str) -> dict:
    """Get a scheduled event and its invitees."""
    event_uuid = _extract_uuid(event_uuid_or_uri)
    async with _shared_client() as c:
        r = await c.get(f"{BASE}/scheduled_events/{event_uuid}", headers=_headers())
        if r.status_code >= 400:
            return {"ok": False, "status": r.status_code, "error": r.text}
        event = r.json().get("resource", {})

        inv = await c.get(
            f"{BASE}/scheduled_events/{event_uuid}/invitees",
            headers=_headers(),
            params={"count": 50},
        )
        invitees = []
        if inv.status_code < 400:
            for i in inv.json().get("collection", []):
                invitees.append(
                    {
                        "name": i.get("name"),
                        "email": i.get("email"),
                        "status": i.get("status"),
                        "timezone": i.get("timezone"),
                        "cancel_url": i.get("cancel_url"),
                        "reschedule_url": i.get("reschedule_url"),
                        "invitee_uri": i.get("uri"),
                    }
                )

        return {
            "ok": True,
            "event_uuid": event_uuid,
            "event_uri": event.get("uri"),
            "name": event.get("name"),
            "status": event.get("status"),
            "start_time": event.get("start_time"),
            "end_time": event.get("end_time"),
            "location": event.get("location"),
            "invitees": invitees,
        }


async def reschedule_appointment(
    event_uuid_or_uri: str,
    new_start_time: str,
    name: str,
    email: str,
    timezone_name: str = "Asia/Dubai",
    phone: str | None = None,
    event_type: str | None = None,
    reason: str = "Rescheduled by customer",
) -> dict:
    """Reschedule by booking the new slot first, then canceling the old event.

    This order avoids losing the appointment if the new slot cannot be booked.
    new_start_time must be a slot returned by get_available_slots.
    """
    event_uuid_or_uri = _s(event_uuid_or_uri)
    new_start_time = _s(new_start_time)
    name = _s(name)
    email = _s(email)
    timezone_name = _s(timezone_name) or "Asia/Dubai"
    phone = _s(phone) or None
    event_type = _s(event_type) or None
    reason = _s(reason) or "Rescheduled by customer"

    booked = await book_appointment(
        start_time=new_start_time,
        name=name,
        email=email,
        timezone_name=timezone_name,
        phone=phone,
        event_type=event_type,
    )
    if not booked.get("ok"):
        return {
            "ok": False,
            "stage": "book_new",
            "error": booked.get("error"),
            "status": booked.get("status"),
        }

    cancelled = await cancel_appointment(event_uuid_or_uri, reason=reason)
    if not cancelled.get("ok"):
        return {
            "ok": False,
            "stage": "cancel_old",
            "message": "New appointment was booked, but canceling the old one failed. Manual follow-up needed.",
            "new_booking": booked,
            "cancel_result": cancelled,
        }

    return {
        "ok": True,
        "message": "Appointment rescheduled.",
        "new_booking": booked,
        "cancelled_old": cancelled,
    }


async def cancel_appointment(event_uuid_or_uri: str, reason: str = "Cancelled by customer") -> dict:
    """Cancel a scheduled event by UUID or event URI."""
    event_uuid_or_uri = _s(event_uuid_or_uri)
    reason = _s(reason) or "Cancelled by customer"
    event_uuid = _extract_uuid(event_uuid_or_uri)
    async with _shared_client() as c:
        r = await c.post(
            f"{BASE}/scheduled_events/{event_uuid}/cancellation",
            headers=_headers(),
            json={"reason": reason},
        )
        detail = r.text
        try:
            detail = r.json()
        except Exception:
            pass
        return {"ok": r.status_code < 400, "status": r.status_code, "detail": detail}


if __name__ == "__main__":
    import asyncio

    async def main():
        print("Listing event types...")
        try:
            event_types = await list_event_types()
        except Exception as e:
            print(f"Error listing event types: {e}")
            print("\nMake sure CALENDLY_TOKEN is set in .env.local.")
            return

        for et in event_types:
            print(f"- {et['name']} ({et['duration']} min)")
            print(f"  uri: {et['uri']}")
            if et.get("scheduling_url"):
                print(f"  url: {et['scheduling_url']}")

        if not os.environ.get("CALENDLY_EVENT_TYPE_URI") and event_types:
            print("\nTip: copy one URI above into .env.local as CALENDLY_EVENT_TYPE_URI=...")

        if os.environ.get("CALENDLY_EVENT_TYPE_URI"):
            print("\nFetching next open slots (14 days)...")
            try:
                slots = await get_available_slots(days_ahead=14)
                if not slots:
                    print("No open slots found in the next 14 days. Trying 30 days...")
                    slots = await get_available_slots(days_ahead=30)
                if not slots:
                    print("No open slots found in the next 30 days.")
                else:
                    print(f"Found {len(slots)} slots. First 5:")
                    for s in slots[:5]:
                        print(f"  - {s}")
            except Exception as e:
                print(f"Error fetching slots: {e}")

            print("\nListing upcoming scheduled events (30 days)...")
            try:
                events = await list_scheduled_events(days_ahead=30)
                if not events:
                    print("No upcoming scheduled events found.")
                else:
                    print(f"Found {len(events)} events. First 5:")
                    for ev in events[:5]:
                        print(f"  - {ev['start_time']} | {ev['name']} | {ev['status']} | uuid={ev['event_uuid']}")
            except Exception as e:
                print(f"Error listing scheduled events: {e}")
        else:
            print("\nSkipping slot lookup because CALENDLY_EVENT_TYPE_URI is not set.")

    asyncio.run(main())











