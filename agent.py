import asyncio
import logging
import os
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from google.genai import types as google_types
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    RunContext,
    TurnHandlingOptions,
    cli,
    function_tool,
    room_io,
)
from livekit.agents.voice.events import CloseReason
from livekit.plugins import (
    ai_coustics,
    google,
)

import prompt as prompts
from tools import customer_memory as mem
from tools import email_tool
from tools import emailjs_tool
from tools import google_calendar_tool
from tools import google_sheets_tool
from tools import handover
from tools import lead_tracker
from tools import phone_tools
from tools import sms_tool
from tools import support_ticket_tool
from tools import voice_lead_email
from tools import weather_tool

logger = logging.getLogger("agent-assistant-26e0")

load_dotenv(".env")
load_dotenv(".env.local", override=False)

# Realtime model + voice are env-selectable so the deployment can move to a
# newer Gemini Live model without touching code. Defaults keep the known-good
# native-audio preview that supports async function calling.
REALTIME_MODEL = os.environ.get(
    "GEMINI_REALTIME_MODEL", "gemini-2.0-flash-exp"
).strip() or "gemini-2.0-flash-exp"
REALTIME_VOICE = os.environ.get("GEMINI_VOICE", "Callirrhoe").strip() or "Callirrhoe"
try:
    REALTIME_TEMPERATURE = float(os.environ.get("GEMINI_TEMPERATURE", "0.5"))
except Exception:
    REALTIME_TEMPERATURE = 0.5
REALTIME_TEMPERATURE = max(0.0, min(2.0, REALTIME_TEMPERATURE))
CUSTOMER_LOAD_TIMEOUT = float(os.environ.get("CUSTOMER_LOAD_TIMEOUT", "3.0"))

_background_tasks: set[asyncio.Task] = set()


def _spawn(coro, label: str = "background task") -> asyncio.Task:
    """Run a fire-and-forget task while keeping a reference alive."""
    task = asyncio.create_task(coro)

    def _done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc:
            logger.error("%s failed: %s", label, exc, exc_info=exc)

    _background_tasks.add(task)
    task.add_done_callback(_done)
    return task


def _meeting_duration_minutes() -> int:
    try:
        return max(1, int(os.environ.get("EMAIL_MEETING_DURATION_MINUTES", "45")))
    except Exception:
        return 45



def _format_slot_for_voice(iso_utc: str, tz_name: str = "Asia/Dubai") -> str:
    """Convert a UTC ISO slot to a human-friendly local time string."""
    try:
        dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
        local = dt.astimezone(ZoneInfo(tz_name))
        return local.strftime("%A, %B %d at %I:%M %p").lstrip("0").replace(" 0", " ")
    except Exception:
        return iso_utc


class DefaultAgent(Agent):
    def __init__(
        self,
        customer: dict | None = None,
        caller_context: str = "",
        *,
        call_phone: str = "",
        channel: str = "voice",
    ) -> None:
        # Website visitors get the dedicated Flowcheq web instructions. The
        # phone profile extras (weather, payments) are never mixed into a web
        # call, so the two channels cannot contaminate each other.
        if channel == "web":
            instructions = prompts.build_web_agent_instructions()
        else:
            instructions = prompts.build_agent_instructions(caller_context)
        super().__init__(instructions=instructions)
        self.customer = customer or {}
        self.bookings: list[dict] = []
        self.call_phone = (call_phone or "").strip()
        self.channel = (channel or "voice").strip()
        # Guards against double EmailJS delivery when both a booking tool
        # call and the enquiry-only tool run in the same call.
        self._flowcheq_email_sent = False
        self._customer_email_sent = False
        self._call_summary_sent = False
        self._sheet_appended = False
        self._reference_id = ""

    @staticmethod
    def _is_missing_detail(value: object) -> bool:
        # Empty/unknown = not collected yet. An explicit "not provided" or
        # "declined" (caller refused/skipped) counts as collected-as-declined.
        text = str(value or "").strip().lower()
        return text == "" or text in {"unknown", "n/a", "none", "null"}

    def _qualification_gaps(
        self,
        *,
        full_name: str = "",
        work_email: str = "",
        whatsapp: str = "",
        brokerage: str = "",
        agent_count: str = "",
        role: str = "",
        interest: str = "",
    ) -> list[str]:
        """Required enquiry details still missing (params fall back to session).

        Checklist: full_name, work_email, whatsapp, brokerage (company),
        agent_count (team size), role, interest. One step at a time: callers
        of this helper ask for gaps[0] only, then retry once it is collected
        or explicitly declined ("Not provided").
        """
        values = {
            "full_name": full_name or self.customer.get("name"),
            "work_email": work_email or self.customer.get("email"),
            "whatsapp": whatsapp or self.call_phone or self.customer.get("phone") or self.customer.get("whatsapp"),
            "brokerage": brokerage or self.customer.get("brokerage") or self.customer.get("company"),
            "agent_count": agent_count or self.customer.get("agent_count"),
            "role": role or self.customer.get("role"),
            "interest": interest or self.customer.get("interest"),
        }
        return [key for key, value in values.items() if self._is_missing_detail(value)]

    def _session_reference_id(self) -> str:
        """One reference per call, shared by DB row, sheet row and emails."""
        if not self._reference_id:
            import secrets

            self._reference_id = f"REQ-{secrets.token_hex(4).upper()}"
        return self._reference_id

    async def _persist_and_notify(
        self,
        *,
        full_name: str = "",
        work_email: str = "",
        whatsapp: str = "",
        brokerage: str = "",
        agent_count: str = "",
        role: str = "",
        interest: str = "",
        consent: bool = True,
        booking_status: str = "",
        meeting_time_utc: str = "",
        meeting_link: str = "",
        html_link: str = "",
        meet_link: str = "",
        google_event_id: str = "",
        meeting_title: str = "",
        conversation_summary: str = "",
        send_customer_confirmation: bool = False,
    ) -> dict:
        """Code-owned side effects for every enquiry (web or phone), in order:

        1. save the enquiry in Postgres (enquiries table, keyed by reference)
        2. append the row to the Google Sheet (once per call)
        3. email the team ticket via EmailJS (always, once per call)
        4. email the customer confirmation via EmailJS (only when a meeting
           was actually booked)

        Each step is best-effort and reported back; a failure in one never
        blocks the others, and the model is told exactly what succeeded.
        """
        reference_id = self._session_reference_id()
        full_name = (full_name or self.customer.get("name") or "").strip()
        work_email = (work_email or self.customer.get("email") or "").strip().lower()
        whatsapp = (whatsapp or self.call_phone or self.customer.get("phone") or "").strip()
        brokerage = (brokerage or self.customer.get("brokerage") or "").strip()
        agent_count = (agent_count or self.customer.get("agent_count") or "").strip()
        role = (role or self.customer.get("role") or "").strip()
        interest = (interest or self.customer.get("interest") or "").strip()
        meeting_link = (meeting_link or meet_link or html_link or "").strip()
        booked = bool(meeting_time_utc and google_event_id)
        status = (booking_status or "").strip() or ("booked" if booked else "no booking")
        source = "voice assistant (website call)" if self.channel == "web" else "voice assistant (phone call)"
        received_at = datetime.now().astimezone().isoformat()

        # Keep session state current for end-of-call saving either way.
        for key, value in (
            ("name", full_name), ("email", work_email), ("phone", whatsapp),
            ("brokerage", brokerage), ("agent_count", agent_count),
            ("role", role), ("interest", interest),
        ):
            if value:
                self.customer[key] = value

        # Checklist completeness for the team: anything still missing (caller
        # hung up early or declined nothing yet) is flagged in the saved row,
        # sheet cell and team ticket so follow-up knows what to ask for.
        gaps = self._qualification_gaps(
            full_name=full_name, work_email=work_email, whatsapp=whatsapp,
            brokerage=brokerage, agent_count=agent_count, role=role, interest=interest,
        )
        summary_note = f"Still to collect: {', '.join(gaps)}." if gaps else ""
        team_summary = (f"{conversation_summary} {summary_note}").strip() if summary_note else (conversation_summary or "")

        outcome: dict[str, Any] = {
            "reference_id": reference_id,
            "db_saved": False,
            "sheet_appended": False,
            "sheet_skipped": False,
            "team_email_sent": False,
            "customer_email_sent": False,
            "meeting_booked": booked,
            "still_to_collect": gaps,
        }

        # 1. Database
        try:
            customer = await self._ensure_customer(phone=whatsapp or None, email=work_email or None, name=full_name or None)
            customer_id = customer.get("id") if customer else None
            if customer_id:
                self.customer = {**self.customer, **customer}
            await mem.record_enquiry(
                reference_id=reference_id,
                customer_id=int(customer_id) if customer_id else None,
                source=source,
                channel=self.channel,
                full_name=full_name,
                work_email=work_email,
                whatsapp=whatsapp,
                brokerage=brokerage,
                agent_count=agent_count,
                role=role,
                interest=interest,
                consent=bool(consent),
                booking_status=status,
                meeting_time=meeting_time_utc or None,
                meeting_link=meeting_link,
                google_event_id=google_event_id,
                conversation_summary=team_summary[:4000],
            )
            outcome["db_saved"] = True
        except Exception:
            logger.exception("Failed to save enquiry to database (ref=%s)", reference_id)

        # 2. Google Sheet (once per call; the DB upsert above can repeat safely)
        if not self._sheet_appended:
            try:
                sheet = await google_sheets_tool.append_enquiry({
                    "received_at": received_at,
                    "reference_id": reference_id,
                    "source": source,
                    "full_name": full_name,
                    "work_email": work_email,
                    "whatsapp": whatsapp,
                    "brokerage": brokerage,
                    "agent_count": agent_count,
                    "role": role,
                    "interest": interest,
                    "consent": "Yes" if consent else "No",
                    "booking_status": status,
                    "meeting_time_utc": meeting_time_utc,
                    "meeting_time_local": _format_slot_for_voice(meeting_time_utc) if meeting_time_utc else "",
                    "meeting_link": meeting_link,
                    "google_event_id": google_event_id,
                    "conversation_summary": team_summary[:2000],
                })
                outcome["sheet_appended"] = bool(sheet.get("ok"))
                outcome["sheet_skipped"] = bool(sheet.get("skipped"))
                if sheet.get("ok") or sheet.get("skipped"):
                    self._sheet_appended = True
            except Exception:
                logger.exception("Failed to append enquiry to Google Sheet (ref=%s)", reference_id)

        fields = {
            "full_name": full_name,
            "work_email": work_email,
            "whatsapp": whatsapp,
            "brokerage": brokerage,
            "agent_count": agent_count,
            "role": role,
            "interest": interest,
            "consent": bool(consent),
            "reference_id": reference_id,
            "received_at": received_at,
            "source": source,
            "conversation_summary": team_summary,
            "meeting_time_utc": meeting_time_utc,
            "meeting_link": meeting_link,
            "html_link": html_link,
            "meet_link": meet_link,
            "google_event_id": google_event_id,
            "meeting_title": meeting_title,
        }

        # 3. Team ticket (always)
        if not self._flowcheq_email_sent:
            try:
                team = await emailjs_tool.send_team_ticket(**fields)
                outcome["team_email_sent"] = bool(team.get("team"))
                self._flowcheq_email_sent = outcome["team_email_sent"]
                self._call_summary_sent = self._flowcheq_email_sent
                if team.get("error"):
                    outcome["team_email_error"] = str(team["error"])[:200]
            except Exception as exc:
                logger.exception("Team ticket email failed (ref=%s)", reference_id)
                outcome["team_email_error"] = str(exc)[:200]

        # 4. Customer confirmation (only for a real booking)
        if send_customer_confirmation and booked and work_email and not self._customer_email_sent:
            try:
                # Customer copy never carries the internal still-to-collect note.
                confirm = await emailjs_tool.send_customer_confirmation(
                    **{**fields, "conversation_summary": conversation_summary or ""}
                )
                outcome["customer_email_sent"] = bool(confirm.get("confirm"))
                self._customer_email_sent = outcome["customer_email_sent"]
                if confirm.get("error"):
                    outcome["customer_email_error"] = str(confirm["error"])[:200]
            except Exception as exc:
                logger.exception("Customer confirmation email failed (ref=%s)", reference_id)
                outcome["customer_email_error"] = str(exc)[:200]

        logger.info(
            "enquiry persisted ref=%s channel=%s booked=%s db=%s sheet=%s team=%s customer=%s",
            reference_id, self.channel, booked, outcome["db_saved"],
            outcome["sheet_appended"], outcome["team_email_sent"], outcome["customer_email_sent"],
        )
        return outcome

    async def _send_call_summary(self, conversation_summary: str = "") -> dict:
        """End-of-call notification via the same persist+notify path.

        Safe to call repeatedly: the sheet row, team ticket and customer
        confirmation are each sent at most once per call (the DB enquiry row
        is upserted by reference so the fuller final summary still lands).
        """
        booking = self.bookings[-1] if self.bookings else None
        outcome = await self._persist_and_notify(
            conversation_summary=conversation_summary or "",
            booking_status="booked" if booking else "no booking",
            meeting_time_utc=(booking or {}).get("start_time", ""),
            meeting_link=(booking or {}).get("meeting_link", "") or (booking or {}).get("meet_link", "") or (booking or {}).get("html_link", ""),
            html_link=(booking or {}).get("html_link", ""),
            meet_link=(booking or {}).get("meet_link", ""),
            google_event_id=(booking or {}).get("google_event_id", "") or (booking or {}).get("event_uuid", ""),
            meeting_title=(booking or {}).get("title", ""),
            send_customer_confirmation=bool(booking),
        )
        return {
            "team": outcome["team_email_sent"],
            "confirm": outcome["customer_email_sent"],
            **outcome,
        }

    @property
    def tools(self):
        """Expose only tools relevant to the current channel."""
        # Exactly one model-facing email tool (send_flowcheq_enquiry):
        # book_appointment and end_call already notify in code, so exposing
        # send_lead_email/send_call_summary_email as well only made the model
        # pick the wrong (stripped-down) path. See _persist_and_notify.
        web_tools = {
            "save_customer_details",
            "end_call",
            "check_availability",
            "book_appointment",
            "list_appointments",
            "cancel_appointment",
            "reschedule_appointment",
            "send_flowcheq_enquiry",
            "handoff_to_human",
            "open_support_ticket",
        }
        phone_tools = {
            "save_customer_details",
            "check_availability",
            "book_appointment",
            "list_appointments",
            "cancel_appointment",
            "reschedule_appointment",
            "check_weather",
            "send_sms",
            "send_booking_sms",
            "send_flowcheq_enquiry",
            "email_owner_schedule",
            "email_booking_summary",
            "end_call",
            "handoff_to_human",
            "transfer_call_to_human",
            "warm_transfer_to_human",
            "open_support_ticket",
        }
        allowed = web_tools if self.channel == "web" else phone_tools
        filtered = []
        for tool in super().tools:
            info = getattr(tool, "info", None)
            name = getattr(info, "name", "") if info is not None else ""
            if name in allowed:
                filtered.append(tool)
        return filtered

    def _customer_id(self) -> int | None:
        cid = self.customer.get("id")
        return int(cid) if cid else None

    def _merge_customer(self, fetched: dict | None) -> dict:
        """Merge a DB customer row into session state without wiping fields
        collected this call (brokerage, agent_count, role, interest, whatsapp
        live only in session until persist). DB rows have no such keys, so a
        wholesale assignment would silently lose them."""
        if fetched:
            clean = {k: v for k, v in fetched.items() if v is not None}
            self.customer = {**self.customer, **clean}
        return self.customer

    async def _ensure_customer(self, phone: str | None = None, email: str | None = None, name: str | None = None) -> dict | None:
        """Create/find a customer record once we know enough to identify them."""
        if self._customer_id():
            return self.customer
        try:
            p = phone or self.customer.get("phone")
            e = email or self.customer.get("email")
            if not p and not e:
                return None
            return self._merge_customer(await mem.get_or_create(phone=p, email=e, name=name))
        except Exception:
            logger.exception("Failed to create/find customer")
            return None

    async def _apply_customer(self, customer: dict | None, caller_context: str = "") -> None:
        """Point the live agent at a loaded customer record.

        Setting ``self.customer`` is what makes end-of-call summaries and
        appointment updates land on the right customer row. This must happen on
        the agent instance, not on a local variable in ``entrypoint``.
        """
        if customer:
            self._merge_customer(customer)
        context = (caller_context or "").strip()
        if not context:
            return
        try:
            await self.update_instructions(prompts.build_agent_instructions(context))
        except Exception:
            logger.exception("Failed to update agent instructions with caller context")

    async def refresh_customer(self) -> None:
        """Reload the caller record after the call has already started."""
        phone = (self.customer or {}).get("phone")
        if not phone:
            return
        try:
            customer = await mem.get_or_create(phone=phone)
            context = await mem.get_context(customer)
            await self._apply_customer(customer, context)
        except Exception:
            logger.exception("Failed to refresh caller memory")

    def _record_lead(
        self,
        *,
        name: str = "",
        location: str = "",
        business: str = "",
        email: str = "",
        phone: str = "",
        appointment: str = "",
        qualified: str = "no",
        interest: str = "",
    ) -> None:
        """Append this lead to the leads CSV (once per lead)."""
        try:
            lead_tracker.record_lead(
                name=name,
                location=location,
                business=business,
                email=email,
                phone=phone,
                appointment=appointment,
                qualified=qualified,
                interest=interest,
                channel=self.channel,
            )
        except Exception:
            logger.exception("Failed to record lead in CSV")

    @function_tool
    async def save_customer_details(
        self,
        context: RunContext,
        name: str = "",
        email: str = "",
        note: str = "",
        city: str = "",
        whatsapp: str = "",
        brokerage: str = "",
        interest: str = "",
        agent_count: str = "",
        role: str = "",
    ):
        """Save the caller's name, email address, WhatsApp, brokerage/company, team size (agent count), role, interest, city, or a useful note. Use this when you learn these details, one step at a time."""
        try:
            # Remember qualification details on the session even before a DB
            # row can be created, so end-of-call persistence can use them.
            for _key, _value in (("whatsapp", whatsapp), ("brokerage", brokerage), ("interest", interest), ("agent_count", agent_count), ("role", role)):
                if _value:
                    self.customer[_key] = _value.strip()
            customer = await self._ensure_customer(phone=whatsapp or None, email=email or None, name=name or None)
            merged_note = note or ""
            if city:
                city_note = f"Customer city: {city.strip()}"
                merged_note = f"{merged_note} | {city_note}".strip(" |") if merged_note else city_note
            if brokerage:
                merged_note = f"{merged_note} | Brokerage/company: {brokerage.strip()}".strip(" |") if merged_note else f"Brokerage/company: {brokerage.strip()}"
            if interest:
                merged_note = f"{merged_note} | Interest: {interest.strip()}".strip(" |") if merged_note else f"Interest: {interest.strip()}"
            if agent_count:
                merged_note = f"{merged_note} | Team size: {agent_count.strip()}".strip(" |") if merged_note else f"Team size: {agent_count.strip()}"
            if role:
                merged_note = f"{merged_note} | Role: {role.strip()}".strip(" |") if merged_note else f"Role: {role.strip()}"
            if not customer or not customer.get("id"):
                # Keep what we learned in memory for this session even if DB is unavailable.
                if name:
                    self.customer["name"] = name
                if email:
                    self.customer["email"] = email
                if city:
                    self.customer["city"] = city
                self._record_lead(
                    name=name,
                    email=email,
                    location=city,
                )
                return {"ok": True, "saved": "session_only", "message": "Details noted for this session."}

            self._merge_customer(await mem.update_customer(
                customer["id"],
                name=name or None,
                email=email or None,
                add_note=merged_note or None,
            ))
            if city:
                self.customer["city"] = city.strip()
            self._record_lead(
                name=name,
                email=email,
                location=city or self.customer.get("city") or "",
            )
            return {"ok": True, "saved": "database", "message": "Customer details saved."}
        except Exception as e:
            logger.exception("save_customer_details failed")
            if name:
                self.customer["name"] = name
            if email:
                self.customer["email"] = email
            if city:
                self.customer["city"] = city
            return {"ok": False, "message": "Could not save details right now.", "error": str(e)[:300]}

    @function_tool
    async def check_availability(self, context: RunContext, days_ahead: int = 7):
        """Check real open appointment slots over the next N days on the Google Calendar.
        Always use this before offering times. Never invent slots.
        If no slots are found, try again with a larger days_ahead value (14, 30, or 60)."""
        if not google_calendar_tool.configured():
            return {
                "ok": False,
                "configured": False,
                "slots": [],
                "message": (
                    "The calendar is not connected yet, so no times can be offered or booked. "
                    "Take the customer's details, continue helpfully, and let the team follow up."
                ),
            }
        requested = days_ahead
        slots: list[str] = []
        checked_ranges: list[int] = []

        # Try requested range first, then widen automatically.
        for window in [requested, 14, 30, 60]:
            window = max(1, min(window, 60))
            if window in checked_ranges:
                continue
            checked_ranges.append(window)
            slots = await google_calendar_tool.get_available_slots(days_ahead=window)
            if slots:
                tz_name = "Asia/Dubai"
                formatted = []
                for s in slots[:8]:
                    formatted.append(
                        {
                            "start_time_utc": s,
                            "local_time": _format_slot_for_voice(s, tz_name),
                            "timezone": tz_name,
                        }
                    )
                return {
                    "ok": True,
                    "configured": True,
                    "slots": formatted,
                    "count_returned": len(formatted),
                    "total_available": len(slots),
                    "checked_days_ahead": window,
                    "message": "Open slots found. Offer a few of these times to the customer.",
                }

        return {
            "ok": True,
            "configured": True,
            "slots": [],
            "checked_days_ahead": checked_ranges,
            "message": (
                "No open slots were found in the next 60 days within booking hours. "
                "Ask the customer for a different time frame or let them know there is currently no availability."
            ),
        }

    @function_tool
    async def book_appointment(
        self,
        context: RunContext,
        start_time_utc: str,
        name: str,
        email: str,
        phone: str = "",
        purpose: str = "",
        customer_city: str = "",
        title: str = "Enquiry",
        chat_summary: str = "",
        brokerage: str = "",
        agent_count: str = "",
        role: str = "",
        interest: str = "",
        whatsapp: str = "",
    ):
        """Book an appointment on the Google Calendar.
        start_time_utc must be one of the slots returned by check_availability.
        Before calling: confirm the chosen time, collect full name, collect email, spell the email back to confirm it, and confirm the meeting purpose.
        Use title='Enquiry' (or the enquiry topic) and chat_summary as a short summary of what the customer needs.
        Also pass brokerage, agent_count, role, interest and whatsapp when known, so the team ticket, database and sheet carry the qualification details.
        On success the tool itself saves the enquiry (database + sheet), emails the team, and emails the customer the meeting time and join link. Do not call the enquiry email tool after a successful booking."""
        tz_name = "Asia/Dubai"
        appt_title = (title or "Enquiry").strip() or "Enquiry"
        description = (chat_summary or purpose or "").strip()
        # Checklist gate: collect every detail first, one step at a time.
        # Nothing is booked while a required detail is still missing and was
        # not explicitly declined ("Not provided" counts as collected).
        gaps = self._qualification_gaps(
            full_name=name, work_email=email, whatsapp=whatsapp or phone,
            brokerage=brokerage, agent_count=agent_count, role=role,
            interest=interest or description or appt_title,
        )
        if gaps:
            return {
                "ok": False,
                "booked": False,
                "needs_details": gaps,
                "message": (
                    f"Before booking, still need: {', '.join(gaps)}. "
                    f"Ask for just the first missing detail next ({gaps[0]}), one question only, "
                    "wait for the answer, then retry this booking tool."
                ),
            }
        result = await google_calendar_tool.book_appointment(
            start_time=start_time_utc,
            name=name,
            email=email,
            timezone_name=tz_name,
            phone=phone or whatsapp or self.customer.get("phone") or None,
            title=appt_title,
            chat_summary=description,
            duration_minutes=_meeting_duration_minutes(),
        )
        if result.get("ok"):
            event_id = result.get("event_id") or ""
            html_link = result.get("html_link") or ""
            meet_link = result.get("meet_link") or result.get("hangout_link") or ""
            booking = {
                "start_time": start_time_utc,
                "start_time_local": _format_slot_for_voice(start_time_utc, tz_name),
                "title": appt_title,
                "description": description,
                "customer_name": name,
                "customer_email": email,
                "customer_phone": (phone or whatsapp or self.call_phone or self.customer.get("phone") or "").strip(),
                "google_event_id": event_id,
                "event_id": event_id,
                "event_uuid": event_id,
                "html_link": html_link,
                "meet_link": meet_link,
                "meeting_link": result.get("meeting_link") or meet_link or html_link,
                "duration_minutes": _meeting_duration_minutes(),
            }
            self.bookings.append(booking)
            self._record_lead(
                name=name,
                email=email,
                phone=(phone or whatsapp or self.call_phone or self.customer.get("phone") or ""),
                location=(customer_city or self.customer.get("city") or ""),
                business=(brokerage or self.customer.get("brokerage") or self.customer.get("company") or ""),
                appointment=_format_slot_for_voice(start_time_utc, tz_name) or start_time_utc,
                qualified="yes",
                interest=(interest or appt_title or "").strip(),
            )

            # Database + sheet + team ticket + customer confirmation, in code.
            outcome = await self._persist_and_notify(
                full_name=name,
                work_email=email,
                whatsapp=whatsapp or phone or self.call_phone,
                brokerage=brokerage,
                agent_count=agent_count,
                role=role,
                interest=interest or appt_title,
                consent=True,
                booking_status="booked",
                meeting_time_utc=start_time_utc,
                meeting_link=booking["meeting_link"],
                html_link=html_link,
                meet_link=meet_link,
                google_event_id=event_id,
                meeting_title=appt_title,
                conversation_summary=description,
                send_customer_confirmation=True,
            )

            # Appointment row (the enquiry row above is saved by the helper).
            try:
                customer = await self._ensure_customer(
                    phone=phone or whatsapp or self.customer.get("phone"),
                    email=email,
                    name=name,
                )
                if customer and customer.get("id"):
                    note_parts = []
                    if appt_title:
                        note_parts.append(f"Meeting title: {appt_title}")
                    if description:
                        note_parts.append(f"Meeting summary: {description}")
                    if customer_city:
                        note_parts.append(f"Customer city: {customer_city}")
                    note = " | ".join(note_parts) if note_parts else None
                    self._merge_customer(await mem.update_customer(customer["id"], name=name, email=email, add_note=note))
                    await mem.record_appointment(
                        customer_id=customer["id"],
                        calendly_event=event_id,
                        start_time=start_time_utc,
                        status="booked",
                        title=appt_title,
                        description=description,
                        duration_minutes=_meeting_duration_minutes(),
                        google_event_id=event_id,
                        html_link=html_link,
                        meet_link=meet_link,
                    )
                    if description:
                        await mem.log_interaction(customer["id"], "voice", f"Booked appointment ({appt_title}). Summary: {description}")
            except Exception:
                logger.exception("Failed to record booking in customer memory")

            sms_sent = False
            sms_note = ""
            if self.channel == "phone":
                sms_target = (phone or whatsapp or self.call_phone or self.customer.get("phone") or "").strip()
                if sms_target:
                    sms_result = await sms_tool.send_booking_sms(booking, sms_target)
                    sms_sent = bool((sms_result or {}).get("ok"))
                    sms_note = " Booking SMS sent." if sms_sent else " Booking SMS could not be sent."

            customer_sent = bool(outcome.get("customer_email_sent"))
            team_sent = bool(outcome.get("team_email_sent"))
            if team_sent and customer_sent:
                email_message = "Confirmation email has been sent to the customer and the Flowcheq team inbox."
            elif team_sent:
                email_message = "The booking was emailed to the Flowcheq team inbox. The customer confirmation email could not be sent."
            elif customer_sent:
                email_message = "Confirmation email has been sent to the customer. The team ticket email could not be sent."
            else:
                email_message = "The appointment is booked, but the confirmation emails could not be sent right now."
            return {
                "ok": True,
                "booked": True,
                "message": f"Appointment booked successfully. {email_message}{sms_note}",
                "start_time_local": _format_slot_for_voice(start_time_utc, tz_name),
                "name": name,
                "email": email,
                "title": appt_title,
                "description": description,
                "event_id": event_id,
                "google_event_id": event_id,
                "event_uuid": event_id,
                "html_link": html_link,
                "meet_link": meet_link,
                "meeting_link": booking["meeting_link"],
                "team_email_sent": team_sent,
                "customer_email_sent": customer_sent,
                "email_sent_owner": team_sent,
                "email_sent_customer": customer_sent,
                "sms_sent": sms_sent,
                "reference_id": outcome.get("reference_id"),
                "db_saved": outcome.get("db_saved"),
                "sheet_appended": outcome.get("sheet_appended"),
            }

        # Booking failed (e.g. the slot was just taken, or the calendar is not
        # connected). The team still gets every detail by email, and the
        # enquiry is saved to the database and sheet; the customer is NOT
        # sent a booking confirmation because nothing was booked.
        self._record_lead(
            name=name,
            email=email,
            phone=(phone or whatsapp or self.call_phone or self.customer.get("phone") or ""),
            location=(customer_city or self.customer.get("city") or ""),
            business=(brokerage or self.customer.get("brokerage") or self.customer.get("company") or ""),
            appointment="",
            qualified="no",
            interest=((interest or purpose or appt_title or "").strip()),
        )
        outcome = await self._persist_and_notify(
            full_name=name,
            work_email=email,
            whatsapp=whatsapp or phone or self.call_phone,
            brokerage=brokerage,
            agent_count=agent_count,
            role=role,
            interest=interest or appt_title,
            consent=True,
            booking_status="booking failed - team to follow up",
            meeting_time_utc="",
            conversation_summary=description,
            send_customer_confirmation=False,
        )
        return {
            "ok": False,
            "booked": False,
            "configured": google_calendar_tool.configured(),
            "message": (
                "The booking could not be completed. The team has been emailed your details and will follow up to arrange a time."
                if outcome.get("team_email_sent")
                else "The booking could not be completed, and the team email could not be sent right now. Offer the website form or WhatsApp as a fallback."
            ),
            "team_email_sent": bool(outcome.get("team_email_sent")),
            "customer_email_sent": False,
            "db_saved": outcome.get("db_saved"),
            "sheet_appended": outcome.get("sheet_appended"),
            "reference_id": outcome.get("reference_id"),
            "error": str(result.get("error") or "")[:300],
        }

    @function_tool
    async def list_appointments(self, context: RunContext, email: str = "", days_ahead: int = 30):
        """List upcoming scheduled appointments. Ask for the customer's email address and use it to filter."""
        events = await google_calendar_tool.list_scheduled_events(
            days_ahead=days_ahead,
            email=email or None,
        )
        if not events:
            return {"ok": True, "appointments": [], "message": "No upcoming appointments found for that request."}
        items = []
        for ev in events[:10]:
            items.append(
                {
                    "event_id": ev.get("event_id"),
                    "google_event_id": ev.get("event_id"),
                    "event_uuid": ev.get("event_id"),
                    "name": ev.get("name"),
                    "start_time_local": _format_slot_for_voice(ev.get("start_time", ""), "Asia/Dubai"),
                    "start_time_utc": ev.get("start_time"),
                    "end_time_utc": ev.get("end_time"),
                    "meeting_link": ev.get("meeting_link"),
                    "status": ev.get("status"),
                }
            )
        return {"ok": True, "appointments": items}

    @function_tool
    async def cancel_appointment(self, context: RunContext, event_id: str, reason: str = "Cancelled by customer"):
        """Cancel an appointment by event_id (from list_appointments). Look up the appointment first and confirm with the customer before canceling."""
        result = await google_calendar_tool.cancel_appointment(event_id, reason=reason)
        if result.get("ok"):
            try:
                await mem.set_appointment_status(event_id, "cancelled")
            except Exception:
                pass
            return {"ok": True, "message": "Appointment canceled.", "event_id": event_id}
        return {"ok": False, "message": "Cancellation failed.", "detail": str(result.get("detail", ""))[:500]}

    @function_tool
    async def reschedule_appointment(
        self,
        context: RunContext,
        event_id: str,
        new_start_time_utc: str,
        name: str,
        email: str,
        phone: str = "",
    ):
        """Reschedule an appointment.
        new_start_time_utc must be a slot from check_availability.
        Look up the appointment first, confirm which one to change, confirm the new time, then reschedule."""
        result = await google_calendar_tool.reschedule_appointment(
            event_id=event_id,
            new_start_time=new_start_time_utc,
            name=name,
            email=email,
            timezone_name="Asia/Dubai",
            phone=phone or self.customer.get("phone") or None,
            duration_minutes=_meeting_duration_minutes(),
        )
        if result.get("ok"):
            new_booking = result.get("new_booking") or {}
            try:
                customer = await self._ensure_customer(phone=phone or self.customer.get("phone"), email=email, name=name)
                if customer and customer.get("id"):
                    self._merge_customer(await mem.update_customer(customer["id"], name=name, email=email))
                    try:
                        old = await mem.get_appointment(event_id)
                    except Exception:
                        old = None
                    await mem.record_appointment(
                        customer_id=customer["id"],
                        calendly_event=new_booking.get("event_id") or event_id,
                        start_time=new_start_time_utc,
                        status="booked",
                        title=(old or {}).get("title") or "Enquiry",
                        description=(old or {}).get("description") or "",
                        duration_minutes=_meeting_duration_minutes(),
                        google_event_id=new_booking.get("event_id") or event_id,
                        html_link=new_booking.get("html_link") or "",
                        meet_link=new_booking.get("meet_link") or "",
                    )
            except Exception:
                logger.exception("Failed to record reschedule in customer memory")
            return {
                "ok": True,
                "message": "Appointment rescheduled successfully.",
                "new_start_time_local": _format_slot_for_voice(new_start_time_utc, "Asia/Dubai"),
                "name": name,
                "email": email,
                "event_id": event_id,
                "meeting_link": new_booking.get("meeting_link"),
            }
        return {
            "ok": False,
            "message": "Reschedule failed. The original appointment may still be active unless stated otherwise.",
            "stage": result.get("stage"),
            "error": str(result.get("error", result.get("detail", "")))[:500],
        }

    @function_tool
    async def check_weather(self, context: RunContext, city: str, when_iso_utc: str = ""):
        """Check current weather and forecast for a city. Use this when discussing appointment times.
        Pass the caller's city or the business city. If checking weather for a specific appointment, pass when_iso_utc."""
        try:
            result = await weather_tool.get_weather_for_city(city=city, when_iso_utc=when_iso_utc or None)
            if not result.get("ok"):
                return {"ok": False, "message": result.get("message", "Could not check weather right now.")}
            return {
                "ok": True,
                "city": result.get("city"),
                "country": result.get("country"),
                "summary": result.get("summary"),
                "current": result.get("current"),
                "at_time": result.get("at_time"),
            }
        except Exception as e:
            logger.exception("check_weather failed")
            return {"ok": False, "message": "Could not check weather right now.", "error": str(e)[:200]}

    # --- Additional tools (stubs / integrations) ---

    @function_tool
    async def get_call_transcript(self, context: RunContext) -> dict:
        """Get the current call transcript. Use when you need to review what was said so far."""
        return await phone_tools.get_call_transcript(context)

    @function_tool
    async def end_call(self, context: RunContext, reason: str = "") -> dict:
        """End the call after the caller says goodbye or is done."""
        try:
            transcript = _extract_transcript(context.session)
            summary = transcript or reason or "Caller ended the call."
            await self._send_call_summary(summary)
        except Exception:
            logger.exception("Failed to send call summary email before ending call")
        try:
            await context.session.aclose()
        except Exception:
            logger.exception("Failed to close the LiveKit agent session")
        return {"ok": True, "message": "Call ended."}

    @function_tool
    async def handoff_to_human(self, context: RunContext, reason: str = "", urgency: str = "normal") -> dict:
        """Warm-transfer the caller to a human with context when they ask for a person or the issue needs human help."""
        return await phone_tools.handoff_to_human(context, reason=reason, urgency=urgency)

    @function_tool
    async def transfer_call_to_human(self, context: RunContext, destination: str = "", ringing_timeout: int = 30) -> str:
        """Cold-transfer the caller to a human on a normal phone number via SIP REFER.

        Use when the caller demands a human, when the matter needs a human decision,
        or during an emergency. Tell the caller what is happening BEFORE calling this
        tool. The session ends once the human answers.

        Args:
            destination: the human's phone number; falls back to HUMAN_HANDOFF_NUMBER.
            ringing_timeout: seconds to wait for the human to pick up.
        """
        return await handover.transfer_call_to_human(context, destination=destination, ringing_timeout=ringing_timeout)

    @function_tool
    async def warm_transfer_to_human(self, context: RunContext, destination: str = "", ringing_timeout: float = 30.0, dtmf: str = "") -> str:
        """Warm-transfer the caller to a human with a spoken briefing.

        The caller is put on hold, the human is dialed into a private room, the
        agent briefs them with the conversation so far, then caller and human are
        connected. Use this for angry callers, sensitive matters, or VIPs.

        Args:
            destination: the human's phone number; falls back to HUMAN_HANDOFF_NUMBER.
            ringing_timeout: seconds to wait for the human to pick up.
            dtmf: optional extension digits to dial after connecting.
        """
        return await handover.warm_transfer_to_human(context, destination=destination, ringing_timeout=ringing_timeout, dtmf=dtmf)

    @function_tool
    async def send_sms(self, context: RunContext, phone_number: str, message: str) -> dict:
        """Send an SMS message. Use only when SMS is configured and the customer has confirmed the number."""
        to = (phone_number or self.call_phone or self.customer.get("phone") or "").strip()
        if not to:
            return {"ok": False, "message": "No phone number available. Ask the caller for the number to text."}
        return await sms_tool.send_sms(to, message)

    @function_tool
    async def send_booking_sms(
        self,
        context: RunContext,
        phone_number: str = "",
        event_uuid: str = "",
    ) -> dict:
        """Send booking details by transactional SMS.

        If the agent is on a live phone call, use the caller's phone number automatically.
        If the agent is on console/chat (no known caller phone), ask the user for their number first.
        Pass event_uuid to send a specific booking; otherwise the latest booking from this call is used.
        """
        to = (phone_number or self.call_phone or self.customer.get("phone") or "").strip()
        if not to:
            return {
                "ok": False,
                "message": "No phone number is available for this conversation. Ask the user for the number to text, then try again.",
            }

        booking = None
        for item in reversed(self.bookings):
            if event_uuid and item.get("event_uuid") != event_uuid.rstrip("/").split("/")[-1]:
                continue
            booking = dict(item)
            break
        if booking is None:
            return {"ok": False, "message": "No booking was made in this call yet, so there are no booking details to text."}

        if not booking.get("start_time_local"):
            booking["start_time_local"] = _format_slot_for_voice(
                str(booking.get("start_time") or ""), "Asia/Dubai"
            )
        booking.setdefault("customer_phone", to)

        result = await sms_tool.send_booking_sms(booking, to)
        if result.get("ok"):
            return {
                "ok": True,
                "message": f"Booking details sent by SMS to {result.get('to', to)}.",
                "to": result.get("to", to),
            }
        return {
            "ok": False,
            "message": result.get("error") or "Could not send the booking SMS right now.",
        }

    @function_tool
    async def search_knowledge_base(self, context: RunContext, query: str) -> dict:
        """Search the business knowledge base for services, pricing, hours, location, or policies."""
        return await phone_tools.search_knowledge_base(context, query=query)

    @function_tool
    async def get_roi_metrics(self, context: RunContext) -> dict:
        """Return business performance metrics for the owner."""
        return await phone_tools.get_roi_metrics(context)

    @function_tool
    async def after_hours_greeting(self, context: RunContext) -> dict:
        """Return an after-hours greeting/message based on the current business time."""
        return await phone_tools.after_hours_greeting(context)

    @function_tool
    async def send_outbound_reminder(self, context: RunContext, phone_number: str, appointment_time: str) -> dict:
        """Send an appointment reminder by SMS when configured."""
        return await phone_tools.send_outbound_reminder(context, phone_number, appointment_time)

    @function_tool
    async def collect_payment(self, context: RunContext, amount: str, currency: str = "NGN", description: str = "") -> dict:
        """Start a payment collection flow when payment provider is configured."""
        return await phone_tools.collect_payment(context, amount, currency=currency, description=description)

    @function_tool
    async def send_whatsapp(self, context: RunContext, phone_number: str, message: str) -> dict:
        """Send a WhatsApp message when WhatsApp is configured."""
        return await phone_tools.send_whatsapp(context, phone_number, message)

    @function_tool
    async def reactivate_dormant_client(self, context: RunContext, phone_number: str, days_since_last_visit: int) -> dict:
        """Send a reactivation message to a dormant client when messaging is configured."""
        return await phone_tools.reactivate_dormant_client(context, phone_number, days_since_last_visit)

    @function_tool
    async def qualify_lead(self, context: RunContext, name: str, phone: str, email: str, service_interest: str) -> dict:
        """Record and score a new lead."""
        self._record_lead(
            name=name,
            email=email,
            phone=phone,
            interest=service_interest,
            qualified="maybe",
        )
        return await phone_tools.qualify_lead(context, name=name, phone=phone, email=email, service_interest=service_interest)

    @function_tool
    async def escalate(self, context: RunContext, category: str, detail: str = "") -> dict:
        """Escalate sensitive or out-of-scope issues to the right human team."""
        return await phone_tools.escalate(context, category=category, detail=detail)

    @function_tool
    async def get_fallback_response(self, context: RunContext) -> dict:
        """Return a safe fallback response when the agent cannot complete a request."""
        return await phone_tools.get_fallback_response(context)

    @function_tool
    async def compliance_check(self, context: RunContext, caller_phone: str = "") -> dict:
        """Check communication compliance before outbound or marketing messages."""
        return await phone_tools.compliance_check(context, caller_phone=caller_phone)

    @function_tool
    async def email_owner_schedule(self, context: RunContext, days_ahead: int = 14) -> dict:
        """Email the owner a digest of upcoming meetings booked for the next few days.

        Use when the owner asks for the schedule or meeting dates, or confirms they
        want it emailed. Bookings are also emailed to the owner automatically.
        """
        result = await email_tool.send_owner_schedule(days_ahead=days_ahead)
        if result.get("ok"):
            count = result.get("appointment_count", 0)
            return {
                "ok": True,
                "message": f"Schedule email sent to the owner with {count} upcoming meeting(s).",
                "appointment_count": count,
            }
        return {
            "ok": False,
            "message": result.get("error", "Could not send the schedule email right now."),
        }

    @function_tool
    async def email_booking_summary(
        self,
        context: RunContext,
        event_uuid: str = "",
        include_customer: bool = False,
    ) -> dict:
        """Email a written summary of a booking made in this call to the owner.

        Use after a successful booking when the caller asks for the summary by email.
        Set include_customer=True only when the caller asked to receive it too.
        """
        booking = None
        for item in reversed(self.bookings):
            if event_uuid and item.get("event_uuid") != event_uuid.rstrip("/").split("/")[-1]:
                continue
            booking = item
            break
        if booking is None:
            return {
                "ok": False,
                "message": "No booking was made in this call yet, so there is no summary to email.",
            }
        result = await email_tool.notify_booking(booking, include_customer=include_customer)
        if result.get("ok"):
            return {
                "ok": True,
                "message": "Booking summary emailed to the owner"
                + (" and the customer." if include_customer else "."),
            }
        return {
            "ok": False,
            "message": "Could not send the booking summary email right now.",
        }

    @function_tool
    async def send_flowcheq_enquiry(
        self,
        context: RunContext,
        full_name: str,
        work_email: str,
        whatsapp: str,
        brokerage: str,
        agent_count: str,
        role: str,
        interest: str,
        consent: bool = True,
    ) -> dict:
        """Save and email a qualified Flowcheq enquiry (website or phone call).

        Use this after collecting the qualification details and a clear yes to
        contact, when no meeting was booked (the caller declined a meeting or
        no time suited them). This is the one enquiry email tool: it saves the
        enquiry to the database and Google Sheet and emails the team ticket.
        No customer confirmation is sent because no meeting was booked; the
        team follows up. Do not use after a successful booking, because the
        booking already saved everything and emailed team and customer.
        """
        if self._flowcheq_email_sent:
            return {"ok": True, "message": "Enquiry already emailed for this call.", "reference_id": self._session_reference_id()}
        if not consent:
            return {
                "ok": False,
                "message": "The caller has not agreed to be contacted, so no email was sent. Ask for permission first.",
            }
        # Checklist gate (same as booking): nothing is sent while a detail is
        # missing and not explicitly declined. Ask for gaps[0] only, then retry.
        gaps = self._qualification_gaps(
            full_name=full_name, work_email=work_email, whatsapp=whatsapp,
            brokerage=brokerage, agent_count=agent_count, role=role, interest=interest,
        )
        if gaps:
            return {
                "ok": False,
                "needs_details": gaps,
                "message": (
                    f"Before sending, still need: {', '.join(gaps)}. "
                    f"Ask for just the first missing detail next ({gaps[0]}), one question only, "
                    "wait for the answer, then retry this tool."
                ),
            }
        outcome = await self._persist_and_notify(
            full_name=full_name,
            work_email=work_email,
            whatsapp=whatsapp,
            brokerage=brokerage,
            agent_count=voice_lead_email._normalize_agent_count(agent_count),
            role=voice_lead_email._normalize_role(role),
            interest=voice_lead_email._normalize_interest(interest),
            consent=consent,
            booking_status="no booking - team to follow up",
            conversation_summary="Qualified enquiry from a voice call with no meeting booked.",
            send_customer_confirmation=False,
        )
        if outcome.get("team_email_sent"):
            return {
                "ok": True,
                "message": "Enquiry saved and emailed to the Flowcheq team inbox. The team will follow up with the caller.",
                "reference_id": outcome.get("reference_id"),
                "team_email_sent": True,
                "customer_email_sent": False,
                "db_saved": outcome.get("db_saved"),
                "sheet_appended": outcome.get("sheet_appended"),
            }
        return {
            "ok": False,
            "message": "The enquiry could not be emailed right now. Offer the WhatsApp number or the website form as a fallback.",
            "error": str(outcome.get("team_email_error") or "")[:300],
            "db_saved": outcome.get("db_saved"),
            "sheet_appended": outcome.get("sheet_appended"),
            "reference_id": outcome.get("reference_id"),
        }

    @function_tool
    async def open_support_ticket(
        self,
        context: RunContext,
        issue: str,
        conversation_summary: str = "",
        customer_name: str = "",
        customer_email: str = "",
        customer_phone: str = "",
    ) -> dict:
        """Open a support ticket when the customer has a complaint or issue you cannot resolve.

        Use this when the caller reports a problem, complaint, billing concern, service issue,
        or request that needs human follow-up and you cannot fix it on the call. Collect the
        key details first, then open the ticket.
        The tool saves the ticket, emails the owner with the summary, and emails the customer
        confirmation that the issue is open for review and they will get a response within 24 hours.
        """
        name = (customer_name or self.customer.get("name") or "").strip()
        email = (customer_email or self.customer.get("email") or "").strip()
        phone = (customer_phone or self.customer.get("phone") or "").strip()
        summary = (conversation_summary or "").strip()
        if not summary:
            # Best-effort fallback from the live session transcript.
            try:
                summary = _extract_transcript(context.session)[-2000:]
            except Exception:
                summary = ""
        try:
            result = await support_ticket_tool.create_support_ticket(
                issue=issue,
                conversation_summary=summary,
                customer_id=self._customer_id(),
                customer_name=name,
                customer_email=email,
                customer_phone=phone,
            )
        except Exception as e:
            logger.exception("open_support_ticket failed")
            return {
                "ok": False,
                "message": "I could not open the support ticket right now.",
                "error": str(e)[:300],
            }

        if result.get("ok"):
            msg = f"Support ticket #{result.get('ticket_id')} is open for review."
            if result.get("customer_notified"):
                msg += " The customer was emailed that they will get a response within 24 hours."
            elif email:
                msg += " The owner was notified, but the customer confirmation email could not be sent."
            else:
                msg += " The owner was notified. No customer confirmation email was sent because there is no customer email on file."
            return {
                "ok": True,
                "ticket_id": result.get("ticket_id"),
                "status": "open",
                "owner_notified": result.get("owner_notified"),
                "customer_notified": result.get("customer_notified"),
                "message": msg,
            }
        return {
            "ok": False,
            "message": "I could not open the support ticket right now. Offer to take the customer's details for follow-up.",
            "detail": result.get("email") or result.get("error"),
        }

    async def on_enter(self):
        # Greet exactly once, with whatever caller memory is already loaded.
        # entrypoint loads the record before session.start (bounded by a short
        # timeout), so this greeting can safely use the name and history.
        name = (self.customer or {}).get("name") or ""
        summary = (self.customer or {}).get("summary") or ""
        notes = (self.customer or {}).get("notes") or ""
        try:
            await self.session.generate_reply(
                instructions=prompts.get_greeting_instructions(name, summary, notes, for_web=self.channel == "web"),
                allow_interruptions=True,
            )
        except Exception:
            logger.exception("Initial greeting failed")


def _setup_process(_proc: object) -> None:
    """Per-process setup: start the email scheduler (must be module-level to pickle)."""
    email_tool.start_scheduler()


server = AgentServer(setup_fnc=_setup_process)

UNKNOWN_CALLER_CONTEXT = (
    "# Caller context\nUnknown caller. Ask for their name naturally, introduce the "
    "business in one short line, and gently learn what they need."
)
PHONE_ONLY_CONTEXT = (
    "# Caller context\nCaller phone number is known. Ask for their name and email naturally."
)


async def _load_caller(phone: str | None) -> tuple[dict, str]:
    """Fetch the caller record + context, bounded so the greeting never stalls."""
    if not phone:
        return {}, UNKNOWN_CALLER_CONTEXT

    async def _load() -> tuple[dict, str]:
        customer = await mem.get_or_create(phone=phone)
        try:
            context = await mem.get_context(customer)
        except Exception:
            logger.exception("Failed to build caller context")
            context = PHONE_ONLY_CONTEXT
        return customer, context

    try:
        return await asyncio.wait_for(_load(), timeout=CUSTOMER_LOAD_TIMEOUT)
    except Exception:
        logger.exception("Failed to load customer by phone")
        return {"phone": phone}, PHONE_ONLY_CONTEXT


def _extract_transcript(session: AgentSession) -> str:
    """Best-effort transcript extraction across LiveKit agent versions."""
    # Try common APIs defensively.
    try:
        history = getattr(session, "history", None)
        # Newer APIs may expose messages() or messages
        messages = None
        if history is not None:
            if callable(getattr(history, "messages", None)):
                messages = history.messages()
            elif hasattr(history, "messages"):
                messages = history.messages
            elif callable(getattr(history, "to_dict", None)):
                data = history.to_dict()
                messages = data.get("items") or data.get("messages") or []
        if not messages:
            chat_ctx = getattr(session, "chat_ctx", None)
            if chat_ctx is not None:
                messages = getattr(chat_ctx, "items", None) or []
        if messages is None:
            return ""
        lines = []
        for m in messages:
            role = getattr(m, "role", None) or (m.get("role") if isinstance(m, dict) else None)
            text = getattr(m, "text_content", None)
            if text is None and isinstance(m, dict):
                text = m.get("text_content") or m.get("content") or ""
            if callable(text):
                text = text()
            if text and str(text).strip():
                lines.append(f"{role or 'message'}: {str(text).strip()}")
        return "\n".join(lines).strip()
    except Exception:
        logger.exception("Failed to extract transcript")
        return ""


@server.rtc_session(agent_name="assistant-26e0")
async def entrypoint(ctx: JobContext):
    await ctx.connect()

    # Warm the Postgres pool while the caller is still connecting/ringing, so
    # the memory lookup before session.start does not pay connection setup.
    _spawn(mem.pool(), label="memory pool warm")

    participant = await ctx.wait_for_participant()
    attrs = getattr(participant, "attributes", None) or {}
    raw_phone = attrs.get("sip.phoneNumber") or attrs.get("sip.phone_number") or attrs.get("phone")
    phone = raw_phone.strip() if isinstance(raw_phone, str) and raw_phone.strip() else None

    # Load memory before the session starts so the instructions and the first
    # greeting already carry the caller's name and history. Bounded by a short
    # timeout; a timeout falls back to a background refresh during the call.
    customer, caller_context = await _load_caller(phone)

    session = AgentSession(
        llm=google.realtime.RealtimeModel(
            model=REALTIME_MODEL,
            voice=REALTIME_VOICE,
            temperature=REALTIME_TEMPERATURE,
            tool_behavior=google_types.Behavior.BLOCKING,
        ),
        # Calm but responsive: wait just long enough for a finished thought,
        # ignore tiny noises as interruptions, and start the reply early.
        turn_handling=TurnHandlingOptions(
            # Patient pacing: wait longer before treating silence as the end
            # of the caller's turn, so the agent does not jump in mid-thought
            # or rush to the next question. See prompt.py pacing rules.
            endpointing={
                "mode": "dynamic",
                "min_delay": 0.8,
                "max_delay": 2.0,
            },
            interruption={
                "enabled": True,
                "mode": "adaptive",
                "min_duration": 0.6,
                "min_words": 3,
                "resume_false_interruption": True,
                "false_interruption_timeout": 1.5,
            },
            preemptive_generation={
                "enabled": True,
                "preemptive_tts": False,
                "max_speech_duration": 8.0,
                "max_retries": 1,
            },
        ),
    )
    # No SIP phone means a browser visitor on the Flowcheq website (or the
    # local console): both use the web qualification and booking flow.
    channel = "phone" if phone else "web"
    agent = DefaultAgent(
        customer=customer,
        caller_context=caller_context,
        call_phone=phone or "",
        channel=channel,
    )

    # If the bounded load timed out (or failed), keep trying while the call runs
    # so late-arriving memory still reaches the session and end-of-call save.
    if phone and not agent.customer.get("id"):
        _spawn(agent.refresh_customer(), label="caller memory refresh")

    finalize_started = False

    async def save_on_end():
        nonlocal finalize_started
        if finalize_started:
            return
        finalize_started = True
        try:
            transcript = _extract_transcript(session)
            if not transcript:
                transcript = "No transcript was captured for this call."

            email_match = re.search(
                r"(?<![\w.-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",
                transcript,
                re.IGNORECASE,
            )
            if email_match:
                agent.customer["email"] = email_match.group(0).lower()

            phone_match = re.search(
                r"(?<!\d)(?:\+\d{7,15}|00\d{8,15}|0\d{8,15})(?!\d)",
                transcript,
            )
            if phone_match:
                normalized_phone = mem.normalize_phone(phone_match.group(0))
                if normalized_phone:
                    agent.customer["phone"] = normalized_phone

            name = str(agent.customer.get("name") or "").strip()
            email = str(agent.customer.get("email") or "").strip().lower()
            phone = str(agent.customer.get("phone") or agent.call_phone or "").strip()

            agent._record_lead(
                name=name,
                email=email,
                phone=phone,
                location=str(agent.customer.get("city") or ""),
                business=str(agent.customer.get("brokerage") or agent.customer.get("company") or ""),
                interest=str(agent.customer.get("interest") or ""),
                appointment="",
                qualified="yes" if agent.bookings else "no",
            )

            immediate_summary = (
                f"Customer name: {name or 'not provided'}\n"
                f"Customer email: {email or 'not provided'}\n"
                f"Customer phone: {phone or 'not provided'}\n"
                f"Booking outcome: {'booked' if agent.bookings else 'no booking confirmed'}\n\n"
                f"Conversation transcript:\n{transcript}"
            )
            sent = await agent._send_call_summary(immediate_summary)
            logger.info(
                "Immediate end-of-call team email: team_email_sent=%s",
                bool(sent.get("team")),
            )

            try:
                customer = await agent._ensure_customer(
                    phone=phone or None,
                    email=email or None,
                    name=name or None,
                )
                if customer:
                    agent.customer = customer
            except Exception:
                logger.exception("Failed to ensure customer at call shutdown")

            cid = agent._customer_id()
            old_summary = str((agent.customer or {}).get("summary") or "")
            try:
                inter, summ = await mem.summarize_conversation(old_summary, transcript)
            except Exception:
                logger.exception("Failed to summarize conversation with Gemini")
                inter = " ".join(transcript.split())[:280] or "Conversation completed."
                summ = old_summary or inter

            if cid:
                try:
                    await mem.update_customer(cid, name=name or None, email=email or None, add_note=inter)
                    await mem.log_interaction(cid, "voice", inter)
                    await mem.set_summary(cid, summ)
                    for booking in agent.bookings:
                        event = booking.get("google_event_id") or booking.get("event_id") or booking.get("event_uuid") or ""
                        if event:
                            await mem.set_appointment_call_summary(event, inter)
                except Exception:
                    logger.exception("Failed to persist the call summary in customer memory")
            else:
                logger.warning("Call ended without a phone or email, so no database customer could be created")

            email_summary = (
                f"{inter}\n\nRolling customer summary:\n{summ}"
                f"\n\nFull transcript:\n{transcript}"
            )
            sent = await agent._send_call_summary(email_summary)
            logger.info(
                "End-of-call lead finalization: customer_id=%s team_email_sent=%s",
                cid,
                bool(sent.get("team")),
            )
        except Exception:
            logger.exception("Failed to save conversation memory on shutdown")

    async def close_google_calendar():
        try:
            await google_calendar_tool.close_clients()
        except Exception:
            logger.exception("Failed to close Google Calendar clients")

    ctx.add_shutdown_callback(save_on_end)
    ctx.add_shutdown_callback(close_google_calendar)

    room_options = room_io.RoomOptions(
        video_input=False,
        audio_input=room_io.AudioInputOptions(
            sample_rate=16000,
            num_channels=1,
            noise_cancellation=ai_coustics.audio_enhancement(
                model=ai_coustics.EnhancerModel.QUAIL_VF_S,
            ),
        ),
    )

    closed = asyncio.Event()
    close_reason: CloseReason | None = None
    close_error: Exception | None = None
    last_assistant_activity = asyncio.get_running_loop().time()
    pending_user_turn = False

    def _mark_assistant_activity(*_args: object) -> None:
        nonlocal last_assistant_activity, pending_user_turn
        last_assistant_activity = asyncio.get_running_loop().time()
        pending_user_turn = False

    def _mark_user_activity(*_args: object) -> None:
        nonlocal pending_user_turn
        pending_user_turn = True

    @session.on("agent_state_changed")
    def _on_agent_state(ev: Any) -> None:
        state = getattr(ev, "new_state", None)
        if state in ("speaking", "thinking"):
            _mark_assistant_activity()

    @session.on("conversation_item_added")
    def _on_item(ev: Any) -> None:
        item = getattr(ev, "item", None)
        role = getattr(item, "role", None)
        if role == "assistant":
            _mark_assistant_activity()
        elif role == "user":
            _mark_user_activity()

    @session.on("user_input_transcribed")
    def _on_user_input(_ev: Any) -> None:
        _mark_user_activity()

    @session.on("error")
    def _on_error(ev: Any) -> None:
        nonlocal close_error
        err = getattr(ev, "error", ev)
        close_error = err if isinstance(err, Exception) else RuntimeError(str(err))
        logger.error("Agent session error: %s", err)

    @session.on("close")
    def _on_close(ev: Any) -> None:
        nonlocal close_reason, close_error
        close_reason = getattr(ev, "reason", None)
        err = getattr(ev, "error", None)
        if err is not None:
            close_error = err if isinstance(err, Exception) else RuntimeError(str(err))
        closed.set()
        _spawn(save_on_end(), label="end-of-call lead finalization")

    async def _mute_watchdog() -> None:
        """Nudge the model if the caller spoke but the agent went silent."""
        nonlocal pending_user_turn, last_assistant_activity
        while not closed.is_set():
            await asyncio.sleep(5)
            if closed.is_set() or session.is_closed:
                return
            if not pending_user_turn:
                continue
            idle_for = asyncio.get_running_loop().time() - last_assistant_activity
            if idle_for < 15:
                continue
            pending_user_turn = False
            last_assistant_activity = asyncio.get_running_loop().time()
            try:
                logger.warning("Agent appears mute after user input; nudging reply")
                await session.generate_reply(
                    instructions=(
                        "The caller is waiting. Respond briefly and clearly now. "
                        "If you were interrupted by a technical issue, apologize once "
                        "in a calm sentence and continue helping."
                    ),
                    allow_interruptions=True,
                )
            except Exception:
                logger.exception("Mute watchdog failed to nudge session")

    watchdog = asyncio.create_task(_mute_watchdog(), name="agent-mute-watchdog")
    try:
        await session.start(
            agent=agent,
            room=ctx.room,
            room_options=room_options,
        )
        # session.start returns once started; wait for close/error.
        await closed.wait()
    except Exception as e:
        close_error = e
        logger.exception("Agent session crashed")
    finally:
        watchdog.cancel()
        try:
            await watchdog
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        if close_error or close_reason == CloseReason.ERROR:
            logger.error("Session ended with error (reason=%s): %s", close_reason, close_error)
        else:
            logger.info("Session closed (reason=%s)", close_reason)


if __name__ == "__main__":
    # Start the reminder/post-meeting scheduler in the worker's main process so
    # it keeps running between calls (job processes also start it via setup_fnc).
    email_tool.start_scheduler()
    cli.run_app(server)






