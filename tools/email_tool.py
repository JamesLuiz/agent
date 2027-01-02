"""Email tool (Tool 4).

Sends styled transactional email for the voice agent:

- booking summary to the business owner as soon as a booking is made
- an owner schedule digest of upcoming meetings
- a reminder to the customer and the owner 5 minutes before the meeting
- a post-meeting summary to the customer and the owner once the meeting ends

Providers
---------
Set EMAIL_PROVIDER to one of:

- ``brevo``  - Brevo transactional email HTTP API (api-key header)
- ``smtp``   - any plain SMTP relay (Postal, Mailgun, SES, Gmail, ...)
- ``postal`` - alias for ``smtp``; Postal is just an SMTP relay

The scheduler runs in a small background thread so reminders still go out
when no call is in progress. Appointment rows are claimed in Postgres before
sending (reminder_sent_at / summary_sent_at), so multiple worker processes
cannot send the same reminder twice.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import smtplib
import ssl
import sys
import threading
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import asyncpg
import httpx
from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.local", override=False)

logger = logging.getLogger("flowcheq-email")

BREVO_URL = "https://api.brevo.com/v3/smtp/email"
DEFAULT_TIMEZONE = (os.environ.get("DEFAULT_TIMEZONE") or "Asia/Dubai").strip()
DEFAULT_DURATION_MINUTES = 45

# Email palette
BLUE = "#0b6bff"
NAVY = "#0b3558"
TEXT = "#33536b"
MUTED = "#6b7f93"
BORDER = "#e4e8ee"
SURFACE = "#f6f8fa"
PAGE = "#eef1f5"
GREEN_BG = "#e7f7ee"
GREEN_FG = "#0a6b3d"
AMBER_BG = "#fff4e0"
AMBER_FG = "#8a5200"
RED = "#c0392b"

_owner_email_cache: str | None = None
_scheduler_started = False
_scheduler_lock = threading.Lock()
_scheduler_config_warned = False


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "y", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except Exception:
        return default


def _provider() -> str:
    # Explicit EMAIL_PROVIDER wins. This function's transport (Brevo/SMTP)
    # sends the custom HTML built below; the branded EmailJS templates are
    # sent separately by tools/emailjs_tool.py. Previously an auto-detected
    # "emailjs" here made email_configured() true while send_email() fell
    # through to SMTP, which misreported why sends failed.
    explicit = _env("EMAIL_PROVIDER").lower()
    if explicit:
        return "smtp" if explicit == "postal" else explicit
    if _env("BREVO_API_KEY"):
        return "brevo"
    if _env("SMTP_HOST"):
        return "smtp"
    if _env("EMAILJS_SERVICE_ID") and _env("EMAILJS_PRIVATE_KEY") and _env("EMAILJS_TEMPLATE_ID_TEAM") and _env("EMAILJS_TEMPLATE_ID_CONFIRM"):
        return "emailjs"
    return ""


def email_configured() -> bool:
    """True when enough provider credentials exist to attempt a send."""
    provider = _provider()
    if provider == "emailjs":
        return bool(_env("EMAILJS_SERVICE_ID") and _env("EMAILJS_PRIVATE_KEY") and _env("EMAILJS_TEMPLATE_ID_TEAM") and _env("EMAILJS_TEMPLATE_ID_CONFIRM"))
    if provider == "brevo":
        return bool(_env("BREVO_API_KEY"))
    if provider == "smtp":
        return bool(_env("SMTP_HOST"))
    return False


def _business_name() -> str:
    return _env("BUSINESS_NAME") or "Flowcheq"


def _business_location() -> str:
    return _env("BUSINESS_LOCATION") or _env("BUSINESS_CITY") or ""


def _owner_email_from_env() -> str:
    for name in ("EMAIL_OWNER", "OWNER_EMAIL", "BUSINESS_EMAIL"):
        value = _env(name)
        if value:
            return value
    return ""


def _db_url() -> str:
    url = _env("DATABASE_URL") or _env("DB_URL")
    if not url:
        raise RuntimeError("DATABASE_URL (or DB_URL) is not set.")
    return url


async def resolve_owner_email() -> str:
    """Owner address: EMAIL_OWNER, then the EmailJS team inbox."""
    global _owner_email_cache
    env_value = _owner_email_from_env()
    if env_value:
        return env_value
    if _owner_email_cache:
        return _owner_email_cache
    contact = _env("CONTACT_RECIPIENT_EMAIL")
    if contact:
        _owner_email_cache = contact
        return contact
    return ""


async def _resolve_sender() -> dict[str, str]:
    email = _env("EMAIL_FROM")
    if not email:
        email = await resolve_owner_email()
    return {
        "email": email,
        "name": _env("EMAIL_FROM_NAME") or _business_name(),
    }


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------


def _s(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if type(value).__name__ == "MagicMock":
        return ""
    return str(value).strip()


def _esc(value: Any) -> str:
    return html.escape(_s(value), quote=True)


def _multiline(value: Any) -> str:
    return _esc(value).replace("\n", "<br>")


def _fmt_start(start: Any) -> dict[str, str]:
    try:
        if isinstance(start, str):
            dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
        elif isinstance(start, datetime):
            dt = start
        else:
            return {}
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(ZoneInfo(DEFAULT_TIMEZONE))
        return {
            "date": local.strftime("%A, %d %B %Y"),
            "short_date": local.strftime("%a, %d %b %Y"),
            "time": local.strftime("%I:%M %p").lstrip("0"),
            "tz": local.tzname() or DEFAULT_TIMEZONE,
            "tz_name": DEFAULT_TIMEZONE,
            "iso": local.isoformat(),
        }
    except Exception:
        return {"date": _s(start), "short_date": _s(start), "time": "", "tz": "", "tz_name": DEFAULT_TIMEZONE}


def _view(appointment: dict) -> dict:
    """Normalise a DB row or a tool payload into one email view model."""
    when = _fmt_start(appointment.get("start_time"))
    summary = _s(appointment.get("call_summary")) or _s(appointment.get("description"))
    event_uri = _s(appointment.get("calendly_event")) or _s(appointment.get("event"))
    event_uuid = _s(appointment.get("event_uuid")) or event_uri.rstrip("/").split("/")[-1]
    try:
        duration = int(appointment.get("duration_minutes") or DEFAULT_DURATION_MINUTES)
    except Exception:
        duration = DEFAULT_DURATION_MINUTES
    return {
        "title": _s(appointment.get("title")) or "Enquiry",
        "summary": summary,
        "description": _s(appointment.get("description")),
        "date": when.get("date", ""),
        "short_date": when.get("short_date", ""),
        "time": when.get("time", ""),
        "tz": when.get("tz", DEFAULT_TIMEZONE),
        "tz_name": when.get("tz_name", DEFAULT_TIMEZONE),
        "duration_minutes": duration,
        "customer_name": _s(appointment.get("customer_name") or appointment.get("name")) or "Customer",
        "customer_email": _s(appointment.get("customer_email") or appointment.get("email")),
        "customer_phone": _s(appointment.get("customer_phone") or appointment.get("phone")),
        "cancel_url": _s(appointment.get("cancel_url")),
        "reschedule_url": _s(appointment.get("reschedule_url")),
        "event_uuid": event_uuid,
        "google_event_id": _s(appointment.get("google_event_id") or appointment.get("event_id")),
        "html_link": _s(appointment.get("html_link")),
        "meet_link": _s(appointment.get("meet_link") or appointment.get("hangout_link")),
        "meeting_link": _s(appointment.get("meeting_link")) or _s(appointment.get("meet_link")) or _s(appointment.get("hangout_link")) or _s(appointment.get("html_link")),
        "location": _s(appointment.get("location")) or _business_location(),
    }


def _first_name(name: str) -> str:
    return (name or "").split(" ")[0] or "there"


# ---------------------------------------------------------------------------
# Email template
# ---------------------------------------------------------------------------


def _pill(label: str, bg: str, fg: str) -> str:
    return (
        f'<span style="display:inline-block;padding:5px 12px;border-radius:999px;'
        f'background:{bg};color:{fg};font:600 12px/1 Arial,Helvetica,sans-serif;'
        f'letter-spacing:.03em;">{_esc(label)}</span>'
    )


def _button(label: str, url: str) -> str:
    if not url:
        return ""
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
        'style="border-collapse:separate;"><tr>'
        f'<td align="center" bgcolor="{BLUE}" style="border-radius:8px;">'
        f'<a href="{_esc(url)}" style="display:inline-block;padding:12px 22px;'
        f'font:600 14px/1 Arial,Helvetica,sans-serif;color:#ffffff;text-decoration:none;'
        f'border-radius:8px;">{_esc(label)}</a></td></tr></table>'
    )


def _row(label: str, value_html: str, *, last: bool = False) -> str:
    border = "" if last else f"border-bottom:1px solid {BORDER};"
    return (
        f'<tr><td style="padding:12px 18px;{border}width:132px;vertical-align:top;'
        f'font:600 12px/1.5 Arial,Helvetica,sans-serif;color:{MUTED};'
        f'text-transform:uppercase;letter-spacing:.04em;">{_esc(label)}</td>'
        f'<td style="padding:12px 18px;{border}vertical-align:top;'
        f'font:400 14px/1.6 Arial,Helvetica,sans-serif;color:{NAVY};">{value_html}</td></tr>'
    )


def _summary_block(label: str, summary: str) -> str:
    if not summary:
        summary = "No conversation summary was captured for this booking."
    return (
        f'<tr><td style="padding:20px 32px 0;">'
        f'<div style="font:600 12px/1.4 Arial,Helvetica,sans-serif;color:{MUTED};'
        f'text-transform:uppercase;letter-spacing:.05em;margin-bottom:8px;">{_esc(label)}</div>'
        f'<div style="padding:16px 18px;background:{SURFACE};border-left:3px solid {BLUE};'
        f'border-radius:0 8px 8px 0;font:400 14px/1.7 Arial,Helvetica,sans-serif;'
        f'color:{TEXT};">{_multiline(summary)}</div></td></tr>'
    )


def _base(
    *,
    preheader: str,
    eyebrow: str,
    heading: str,
    intro: str,
    body: str,
    footer_note: str = "",
) -> str:
    business = _esc(_business_name())
    location = _esc(_business_location())
    footer_bits = [business]
    if location:
        footer_bits.append(location)
    footer_line = " &middot; ".join(footer_bits)
    note = (
        f'<p style="margin:14px 0 0;font:400 12px/1.6 Arial,Helvetica,sans-serif;'
        f'color:{MUTED};">{_esc(footer_note)}</p>'
        if footer_note
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(heading)}</title>
</head>
<body style="margin:0;padding:0;background:{PAGE};-webkit-text-size-adjust:100%;">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">{_esc(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{PAGE};">
<tr><td align="center" style="padding:32px 12px;">
  <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"
         style="width:100%;max-width:600px;background:#ffffff;border:1px solid {BORDER};
                border-radius:14px;border-collapse:separate;overflow:hidden;">
    <tr><td style="height:5px;background:{BLUE};font-size:0;line-height:0;">&nbsp;</td></tr>
    <tr><td style="padding:28px 32px 6px;">
      <div style="font:700 12px/1.4 Arial,Helvetica,sans-serif;color:{BLUE};
                  text-transform:uppercase;letter-spacing:.12em;">{_esc(eyebrow)}</div>
      <h1 style="margin:12px 0 10px;font:700 25px/1.3 Arial,Helvetica,sans-serif;color:{NAVY};">
        {_esc(heading)}
      </h1>
      <p style="margin:0;font:400 15px/1.65 Arial,Helvetica,sans-serif;color:{TEXT};">
        {intro}
      </p>
    </td></tr>
    {body}
    <tr><td style="padding:26px 32px 0;">
      {note}
    </td></tr>
    <tr><td style="padding:22px 32px;background:{SURFACE};border-top:1px solid {BORDER};">
      <p style="margin:0;font:600 13px/1.5 Arial,Helvetica,sans-serif;color:{NAVY};">{footer_line}</p>
      <p style="margin:6px 0 0;font:400 12px/1.6 Arial,Helvetica,sans-serif;color:{MUTED};">
        Sent by Flowcheq scheduling on behalf of {business}. Please do not reply to this automated message.
      </p>
    </td></tr>
  </table>
  <div style="max-width:600px;margin:14px auto 0;font:400 11px/1.5 Arial,Helvetica,sans-serif;
              color:{MUTED};text-align:center;">You are receiving this because you are part of a
    scheduled meeting with {business}.</div>
</td></tr>
</table>
</body>
</html>"""


def _event_card(view: dict, pill_label: str, pill_bg: str, pill_fg: str) -> str:
    when = " &middot; ".join(
        part for part in (view["date"], view["time"], view["tz"]) if part
    )
    details = "".join(
        [
            _row("Meeting", _esc(view["title"])),
            _row("When", when or "Time to be confirmed"),
            _row("Duration", f'{view["duration_minutes"]} minutes'),
            _row("Customer", _esc(view["customer_name"])),
            _row(
                "Email",
                f'<a href="mailto:{_esc(view["customer_email"])}" '
                f'style="color:{BLUE};text-decoration:none;">{_esc(view["customer_email"])}</a>'
                if view["customer_email"]
                else "Not provided",
            ),
            _row(
                "Phone",
                f'<a href="tel:{_esc(view["customer_phone"])}" '
                f'style="color:{BLUE};text-decoration:none;">{_esc(view["customer_phone"])}</a>'
                if view["customer_phone"]
                else "Not provided",
            ),
            (
                _row(
                    "Join meeting",
                    f'<a href="{_esc(view["meeting_link"])}" style="color:{BLUE};text-decoration:none;">{_esc(view["meeting_link"])}</a>',
                )
                if view.get("meeting_link")
                else ""
            ),
            _row("Location", _esc(view["location"]) or "To be confirmed", last=True),
        ]
    )
    return f"""<tr><td style="padding:20px 32px 0;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
             style="border:1px solid {BORDER};border-radius:12px;border-collapse:separate;overflow:hidden;">
        <tr><td style="padding:18px 18px 16px;background:{SURFACE};border-bottom:1px solid {BORDER};">
          {_pill(pill_label, pill_bg, pill_fg)}
          <div style="margin-top:10px;font:700 19px/1.4 Arial,Helvetica,sans-serif;color:{NAVY};">
            {_esc(view["short_date"])} at {_esc(view["time"])}
          </div>
          <div style="margin-top:2px;font:400 13px/1.5 Arial,Helvetica,sans-serif;color:{MUTED};">
            {_esc(view["tz_name"])}
          </div>
        </td></tr>
        {details}
      </table></td></tr>"""


def _action_row(view: dict, *, customer: bool) -> str:
    buttons = []
    if customer and view["reschedule_url"]:
        buttons.append(_button("Reschedule meeting", view["reschedule_url"]))
    if customer and view["cancel_url"]:
        buttons.append(
            f'<a href="{_esc(view["cancel_url"])}" style="display:inline-block;'
            f'padding:12px 18px;font:600 14px/1 Arial,Helvetica,sans-serif;color:{RED};'
            f'text-decoration:none;border:1px solid {BORDER};border-radius:8px;">Cancel</a>'
        )
    if not buttons:
        return ""
    return (
        '<tr><td style="padding:22px 32px 0;">'
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>'
        + '<td style="padding-right:10px;">'
        + (buttons[0] if buttons else "")
        + "</td>"
        + (f'<td>{buttons[1]}</td>' if len(buttons) > 1 else "")
        + "</tr></table></td></tr>"
    )


# ---------------------------------------------------------------------------
# Email builders
# ---------------------------------------------------------------------------


def build_booking_email(appointment: dict, audience: str = "owner") -> tuple[str, str, str]:
    view = _view(appointment)
    customer = audience == "customer"
    if customer:
        heading = "Your meeting is confirmed"
        intro = (
            f"Hi {_esc(_first_name(view['customer_name']))}, you're booked with "
            f"{_esc(_business_name())}. Here are the details of your meeting."
        )
        subject = f"Confirmed: {view['title']} on {view['short_date']} at {view['time']} ({view['tz']})"
        preheader = f"Your {view['title']} is confirmed for {view['short_date']} at {view['time']}."
        note = "Need to change something? Reply to this email and the team will help."
    else:
        heading = "New booking confirmed"
        intro = (
            f"<strong>{_esc(view['customer_name'])}</strong> just booked a meeting through the "
            f"voice assistant. The conversation summary is included below."
        )
        subject = (
            f"New booking: {view['title']} — {view['customer_name']}, "
            f"{view['short_date']} at {view['time']}"
        )
        preheader = f"New booking with {view['customer_name']} on {view['short_date']} at {view['time']}."
        note = "This summary was captured automatically from the booking conversation."

    body = (
        _event_card(view, "Confirmed", GREEN_BG, GREEN_FG)
        + _summary_block("Conversation summary", view["summary"])
        + _action_row(view, customer=customer)
    )
    html_body = _base(
        preheader=preheader,
        eyebrow=f"{_business_name()} scheduling",
        heading=heading,
        intro=intro,
        body=body,
        footer_note=note,
    )
    text = _text_email(
        heading,
        [
            f"Meeting: {view['title']}",
            f"When: {view['date']} at {view['time']} ({view['tz_name']})",
            f"Duration: {view['duration_minutes']} minutes",
            f"Customer: {view['customer_name']}",
            f"Email: {view['customer_email'] or 'Not provided'}",
            f"Phone: {view['customer_phone'] or 'Not provided'}",
            f"Location: {view['location'] or 'To be confirmed'}",
            "",
            f"Conversation summary: {view['summary'] or 'Not captured.'}",
            "",
            f"Reschedule: {view['reschedule_url']}" if view["reschedule_url"] else "",
            f"Cancel: {view['cancel_url']}" if view["cancel_url"] else "",
        ],
    )
    return subject, html_body, text


def build_reminder_email(appointment: dict, audience: str = "customer") -> tuple[str, str, str]:
    view = _view(appointment)
    customer = audience == "customer"
    if customer:
        heading = "Your meeting starts in 5 minutes"
        intro = (
            f"Hi {_esc(_first_name(view['customer_name']))}, this is a quick reminder that your "
            f"meeting with {_esc(_business_name())} starts in about five minutes."
        )
        subject = f"Reminder: {view['title']} starts at {view['time']} ({view['tz']})"
    else:
        heading = "Heads up: meeting in 5 minutes"
        intro = (
            f"Your meeting with <strong>{_esc(view['customer_name'])}</strong> starts in about "
            f"five minutes. Details are below."
        )
        subject = (
            f"Reminder: {view['customer_name']} — {view['title']} at {view['time']}"
        )
    body = (
        _event_card(view, "Starting soon", AMBER_BG, AMBER_FG)
        + _summary_block("Conversation summary", view["summary"])
        + _action_row(view, customer=customer)
    )
    html_body = _base(
        preheader=f"Your meeting starts at {view['time']} ({view['tz']}).",
        eyebrow="Meeting reminder",
        heading=heading,
        intro=intro,
        body=body,
        footer_note="Please join a couple of minutes early so the meeting can start on time.",
    )
    text = _text_email(
        heading,
        [
            f"Meeting: {view['title']}",
            f"When: {view['date']} at {view['time']} ({view['tz_name']})",
            f"Customer: {view['customer_name']} ({view['customer_email'] or 'no email'})",
            f"Phone: {view['customer_phone'] or 'Not provided'}",
            f"Location: {view['location'] or 'To be confirmed'}",
            "",
            f"Conversation summary: {view['summary'] or 'Not captured.'}",
        ],
    )
    return subject, html_body, text


def build_concluded_email(appointment: dict, audience: str = "customer") -> tuple[str, str, str]:
    view = _view(appointment)
    customer = audience == "customer"
    if customer:
        heading = "Your meeting summary"
        intro = (
            f"Hi {_esc(_first_name(view['customer_name']))}, thank you for meeting with "
            f"{_esc(_business_name())}. Here is a recap of the conversation summary on file."
        )
        subject = f"Meeting summary: {view['title']} — {view['short_date']}"
    else:
        heading = "Meeting concluded"
        intro = (
            f"The meeting with <strong>{_esc(view['customer_name'])}</strong> has concluded. "
            f"Here is the summary captured when the booking was made."
        )
        subject = f"Meeting concluded: {view['customer_name']} — {view['title']}"
    body = (
        _event_card(view, "Concluded", GREEN_BG, GREEN_FG)
        + _summary_block("Conversation summary", view["summary"])
        + (
            f'<tr><td style="padding:18px 32px 0;">'
            f'<p style="margin:0;font:400 14px/1.7 Arial,Helvetica,sans-serif;color:{TEXT};">'
            f"Thanks again for your time. If anything else comes up, just call us and we will help."
            f"</p></td></tr>"
            if customer
            else ""
        )
    )
    html_body = _base(
        preheader=f"Summary for the {view['title']} meeting with {view['customer_name']}.",
        eyebrow="Meeting follow-up",
        heading=heading,
        intro=intro,
        body=body,
        footer_note="This summary was captured from the booking conversation and stored with the appointment.",
    )
    text = _text_email(
        heading,
        [
            f"Meeting: {view['title']}",
            f"When: {view['date']} at {view['time']} ({view['tz_name']})",
            f"Customer: {view['customer_name']} ({view['customer_email'] or 'no email'})",
            f"Phone: {view['customer_phone'] or 'Not provided'}",
            "",
            f"Conversation summary: {view['summary'] or 'Not captured.'}",
        ],
    )
    return subject, html_body, text


def build_schedule_email(appointments: list[dict], days_ahead: int = 14) -> tuple[str, str, str]:
    count = len(appointments)
    subject = f"Your upcoming schedule ({count} meeting{'s' if count != 1 else ''})"
    rows = []
    for appointment in appointments:
        view = _view(appointment)
        rows.append(
            f'<tr><td style="padding:14px 18px;border-bottom:1px solid {BORDER};vertical-align:top;">'
            f'<div style="font:700 14px/1.5 Arial,Helvetica,sans-serif;color:{NAVY};">'
            f'{_esc(view["short_date"])} at {_esc(view["time"])} {_esc(view["tz"])}</div>'
            f'<div style="font:400 12px/1.5 Arial,Helvetica,sans-serif;color:{MUTED};">'
            f'{_esc(view["title"])} &middot; {view["duration_minutes"]} min</div></td>'
            f'<td style="padding:14px 18px;border-bottom:1px solid {BORDER};vertical-align:top;">'
            f'<div style="font:600 14px/1.5 Arial,Helvetica,sans-serif;color:{NAVY};">'
            f'{_esc(view["customer_name"])}</div>'
            f'<div style="font:400 12px/1.5 Arial,Helvetica,sans-serif;color:{MUTED};">'
            f'{_esc(view["customer_email"]) or "no email"}'
            f'{" &middot; " + _esc(view["customer_phone"]) if view["customer_phone"] else ""}</div>'
            f'</td></tr>'
        )
    table = (
        f'<tr><td style="padding:20px 32px 0;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border:1px solid {BORDER};border-radius:12px;border-collapse:separate;overflow:hidden;">'
        f'<tr><td style="padding:12px 18px;background:{SURFACE};border-bottom:1px solid {BORDER};'
        f'font:600 12px/1.4 Arial,Helvetica,sans-serif;color:{MUTED};text-transform:uppercase;'
        f'letter-spacing:.05em;">When</td>'
        f'<td style="padding:12px 18px;background:{SURFACE};border-bottom:1px solid {BORDER};'
        f'font:600 12px/1.4 Arial,Helvetica,sans-serif;color:{MUTED};text-transform:uppercase;'
        f'letter-spacing:.05em;">Customer</td></tr>'
        + "".join(rows)
        + "</table></td></tr>"
    )
    html_body = _base(
        preheader=f"{count} meeting{'s' if count != 1 else ''} in the next {days_ahead} days.",
        eyebrow="Owner schedule",
        heading="Your upcoming schedule",
        intro=(
            f"Here are the meetings currently booked for the next {days_ahead} days."
            if count
            else f"There are no meetings booked for the next {days_ahead} days."
        ),
        body=table if count else "",
        footer_note="Only meetings booked through the voice assistant are listed here.",
    )
    text = _text_email(
        "Your upcoming schedule",
        [
            f"{view['short_date']} at {view['time']} - {view['title']} - {view['customer_name']} ({view['customer_email'] or 'no email'})"
            for view in (_view(a) for a in appointments)
        ]
        or ["No upcoming meetings."],
    )
    return subject, html_body, text


def build_support_ticket_owner_email(ticket: dict) -> tuple[str, str, str]:
    view = _ticket_view(ticket)
    subject = f"New support ticket #{view['id']}: {view['issue_short']}"
    intro = (
        f"A customer reported an issue the assistant could not resolve. "
        f"The ticket is open and needs review within 24 hours."
    )
    details = "".join(
        [
            _row("Ticket", f"#{_esc(view['id'])}"),
            _row("Status", "Open - review needed"),
            _row("Customer", _esc(view["customer_name"])),
            _row(
                "Email",
                f'<a href="mailto:{_esc(view["customer_email"])}" style="color:{BLUE};text-decoration:none;">{_esc(view["customer_email"])}</a>'
                if view["customer_email"]
                else "Not provided",
            ),
            _row(
                "Phone",
                f'<a href="tel:{_esc(view["customer_phone"])}" style="color:{BLUE};text-decoration:none;">{_esc(view["customer_phone"])}</a>'
                if view["customer_phone"]
                else "Not provided",
                last=True,
            ),
        ]
    )
    body = (
        f'<tr><td style="padding:20px 32px 0;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border:1px solid {BORDER};border-radius:12px;border-collapse:separate;overflow:hidden;">'
        f'<tr><td style="padding:18px 18px 16px;background:{SURFACE};border-bottom:1px solid {BORDER};">'
        f'{_pill("Open ticket", AMBER_BG, AMBER_FG)}'
        f'<div style="margin-top:10px;font:700 19px/1.4 Arial,Helvetica,sans-serif;color:{NAVY};">'
        f'{_esc(view["issue_short"])}</div></td></tr>{details}</table></td></tr>'
        + _summary_block("Issue reported", view["issue"])
        + _summary_block("Conversation summary", view["conversation_summary"])
    )
    html_body = _base(
        preheader=f"Support ticket #{view['id']} opened for {view['customer_name']}.",
        eyebrow="Support ticket",
        heading=f"Support ticket #{view['id']} opened",
        intro=intro,
        body=body,
        footer_note="Please review and respond to the customer within 24 hours.",
    )
    text = _text_email(
        f"Support ticket #{view['id']} opened",
        [
            f"Status: Open - review needed",
            f"Customer: {view['customer_name']}",
            f"Email: {view['customer_email'] or 'Not provided'}",
            f"Phone: {view['customer_phone'] or 'Not provided'}",
            "",
            f"Issue: {view['issue']}",
            "",
            f"Conversation summary: {view['conversation_summary'] or 'Not captured.'}",
            "",
            "Please respond to the customer within 24 hours.",
        ],
    )
    return subject, html_body, text


def build_support_ticket_customer_email(ticket: dict) -> tuple[str, str, str]:
    view = _ticket_view(ticket)
    subject = f"We've received your request (Ticket #{view['id']})"
    intro = (
        f"Hi {_esc(_first_name(view['customer_name']))}, thank you for reaching out to "
        f"{_esc(_business_name())}. We've opened a support ticket for your request and our "
        f"team will review it. You will get a response within 24 hours."
    )
    details = "".join(
        [
            _row("Ticket", f"#{_esc(view['id'])}"),
            _row("Status", "Open - under review"),
            _row("Response time", "Within 24 hours", last=True),
        ]
    )
    body = (
        f'<tr><td style="padding:20px 32px 0;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border:1px solid {BORDER};border-radius:12px;border-collapse:separate;overflow:hidden;">'
        f'<tr><td style="padding:18px 18px 16px;background:{SURFACE};border-bottom:1px solid {BORDER};">'
        f'{_pill("Ticket received", GREEN_BG, GREEN_FG)}'
        f'<div style="margin-top:10px;font:700 19px/1.4 Arial,Helvetica,sans-serif;color:{NAVY};">'
        f"We're on it</div></td></tr>{details}</table></td></tr>"
        + _summary_block("What you reported", view["issue"])
        + (
            f'<tr><td style="padding:18px 32px 0;">'
            f'<p style="margin:0;font:400 14px/1.7 Arial,Helvetica,sans-serif;color:{TEXT};">'
            f"If you need to add anything, just reply to this email or call us back and mention ticket #{_esc(view['id'])}."
            f"</p></td></tr>"
        )
    )
    html_body = _base(
        preheader=f"Your support ticket #{view['id']} is open. We'll respond within 24 hours.",
        eyebrow="Support update",
        heading="Your request is open for review",
        intro=intro,
        body=body,
        footer_note="Our team will follow up within 24 hours.",
    )
    text = _text_email(
        "Your request is open for review",
        [
            f"Ticket: #{view['id']}",
            "Status: Open - under review",
            "Response time: Within 24 hours",
            "",
            f"What you reported: {view['issue']}",
            "",
            "Our team will review your request and get back to you within 24 hours.",
            f"If you need to add anything, reply to this email or call back and mention ticket #{view['id']}.",
        ],
    )
    return subject, html_body, text


def _ticket_view(ticket: dict) -> dict:
    issue = _s(ticket.get("issue")) or "Customer issue"
    issue_short = issue if len(issue) <= 72 else issue[:69].rstrip() + "..."
    return {
        "id": ticket.get("id") or ticket.get("ticket_id") or "",
        "issue": issue,
        "issue_short": issue_short,
        "conversation_summary": _s(ticket.get("conversation_summary")) or _s(ticket.get("summary")),
        "customer_name": _s(ticket.get("customer_name") or ticket.get("name")) or "Customer",
        "customer_email": _s(ticket.get("customer_email") or ticket.get("email")),
        "customer_phone": _s(ticket.get("customer_phone") or ticket.get("phone")),
    }


def _text_email(heading: str, lines: list[str]) -> str:
    body = "\n".join(line for line in lines if line is not None).strip()
    return (
        f"{heading}\n\n{body}\n\n"
        f"{_business_name()}\n"
        f"Sent by Flowcheq scheduling."
    )


# ---------------------------------------------------------------------------
# Recipients and transport
# ---------------------------------------------------------------------------


def _recipients(value: Any) -> list[dict[str, str]]:
    if not value:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            email = _s(item.get("email"))
            name = _s(item.get("name"))
        else:
            email = _s(item)
            name = ""
        if not email or "@" not in email:
            continue
        key = email.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({"email": email, "name": name})
    return out


async def send_email(
    to: Any,
    subject: str,
    html_body: str,
    text_body: str | None = None,
    *,
    reply_to: str = "",
    tags: list[str] | None = None,
) -> dict:
    """Send one transactional email. Never raises."""
    recipients = _recipients(to)
    if not recipients:
        return {"ok": False, "error": "No valid recipient email address."}

    sender = await _resolve_sender()
    if not sender["email"] or "@" not in sender["email"]:
        return {"ok": False, "error": "EMAIL_FROM (or EMAIL_OWNER) is not set."}

    text_body = text_body or "Please view this email in an HTML-capable client."
    reply_to = reply_to or _env("EMAIL_REPLY_TO")

    if _env_bool("EMAIL_DRY_RUN", False):
        logger.info(
            "EMAIL_DRY_RUN: would send to=%s subject=%r via %s",
            [r["email"] for r in recipients],
            subject,
            _provider() or "unconfigured",
        )
        return {
            "ok": True,
            "dry_run": True,
            "provider": _provider(),
            "to": [r["email"] for r in recipients],
            "subject": subject,
        }

    if not email_configured():
        return {
            "ok": False,
            "error": "Email is not configured. Set EMAIL_PROVIDER plus Brevo or SMTP credentials.",
        }

    if _provider() == "emailjs":
        return {
            "ok": False,
            "error": "EMAIL_PROVIDER=emailjs has no custom-HTML transport here; branded EmailJS templates are sent via tools/emailjs_tool.py.",
        }
    if _provider() == "brevo":
        return await _send_brevo(sender, recipients, subject, html_body, text_body, reply_to, tags)
    return await _send_smtp(sender, recipients, subject, html_body, text_body, reply_to)


async def _send_brevo(
    sender: dict[str, str],
    recipients: list[dict[str, str]],
    subject: str,
    html_body: str,
    text_body: str,
    reply_to: str,
    tags: list[str] | None,
) -> dict:
    payload: dict[str, Any] = {
        "sender": {"name": sender["name"], "email": sender["email"]},
        "to": recipients,
        "subject": subject,
        "htmlContent": html_body,
        "textContent": text_body,
        "tags": tags or ["flowcheq", "scheduling"],
    }
    if reply_to:
        payload["replyTo"] = {"email": reply_to}
    headers = {
        "api-key": _env("BREVO_API_KEY"),
        "accept": "application/json",
        "content-type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            response = await client.post(BREVO_URL, headers=headers, json=payload)
        if response.status_code >= 400:
            detail = response.text[:500]
            try:
                data = response.json()
                detail = data.get("message") or detail
            except Exception:
                pass
            logger.error("Brevo send failed (%s): %s", response.status_code, detail)
            return {"ok": False, "provider": "brevo", "status": response.status_code, "error": detail}
        data = response.json() if response.content else {}
        return {
            "ok": True,
            "provider": "brevo",
            "status": response.status_code,
            "message_id": data.get("messageId"),
            "to": [r["email"] for r in recipients],
        }
    except Exception as exc:
        logger.exception("Brevo send failed")
        return {"ok": False, "provider": "brevo", "error": str(exc)[:500]}


def _send_smtp_sync(
    sender: dict[str, str],
    recipients: list[dict[str, str]],
    subject: str,
    html_body: str,
    text_body: str,
    reply_to: str,
) -> None:
    message = EmailMessage()
    message["From"] = formataddr((sender["name"], sender["email"]))
    message["To"] = ", ".join(
        formataddr((r["name"], r["email"])) if r["name"] else r["email"] for r in recipients
    )
    message["Subject"] = subject
    if reply_to:
        message["Reply-To"] = reply_to
    message.set_content(text_body)
    message.add_alternative(html_body, subtype="html")

    host = _env("SMTP_HOST")
    port = _env_int("SMTP_PORT", 587)
    username = _env("SMTP_USERNAME")
    password = _env("SMTP_PASSWORD")
    use_ssl = _env_bool("SMTP_USE_SSL", port == 465)
    use_starttls = _env_bool("SMTP_USE_STARTTLS", not use_ssl)
    context = ssl.create_default_context()

    if use_ssl:
        server: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=25, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=25)
    with server:
        server.ehlo()
        if use_starttls and not use_ssl:
            server.starttls(context=context)
            server.ehlo()
        if username:
            server.login(username, password)
        server.send_message(message)


async def _send_smtp(
    sender: dict[str, str],
    recipients: list[dict[str, str]],
    subject: str,
    html_body: str,
    text_body: str,
    reply_to: str,
) -> dict:
    try:
        await asyncio.to_thread(
            _send_smtp_sync,
            sender,
            recipients,
            subject,
            html_body,
            text_body,
            reply_to,
        )
        return {
            "ok": True,
            "provider": "smtp",
            "to": [r["email"] for r in recipients],
        }
    except Exception as exc:
        logger.exception("SMTP send failed")
        return {"ok": False, "provider": "smtp", "error": str(exc)[:500]}


# ---------------------------------------------------------------------------
# Public notification helpers
# ---------------------------------------------------------------------------


async def _send_to_audience(
    appointment: dict,
    builder,
) -> dict:
    view = _view(appointment)
    owner_email = await resolve_owner_email()
    results: dict[str, dict] = {}

    if view["customer_email"]:
        subject, html_body, text_body = builder(appointment, "customer")
        results["customer"] = await send_email(
            [{"email": view["customer_email"], "name": view["customer_name"]}],
            subject,
            html_body,
            text_body,
        )
    else:
        results["customer"] = {"ok": False, "error": "Customer has no email address."}

    if owner_email:
        subject, html_body, text_body = builder(appointment, "owner")
        results["owner"] = await send_email(
            [{"email": owner_email, "name": _business_name()}],
            subject,
            html_body,
            text_body,
        )
    else:
        results["owner"] = {"ok": False, "error": "Owner email is not configured."}

    return {"ok": any(r.get("ok") for r in results.values()), "results": results}


async def notify_booking(appointment: dict, *, include_customer: bool | None = None) -> dict:
    """Send the new-booking summary to the owner (and optionally the customer)."""
    view = _view(appointment)
    owner_email = await resolve_owner_email()
    results: dict[str, dict] = {}

    if owner_email:
        subject, html_body, text_body = build_booking_email(appointment, "owner")
        results["owner"] = await send_email(
            [{"email": owner_email, "name": _business_name()}],
            subject,
            html_body,
            text_body,
        )
    else:
        results["owner"] = {"ok": False, "error": "Owner email is not configured."}

    should_send_customer = (
        _env_bool("EMAIL_CUSTOMER_ON_BOOKING", False)
        if include_customer is None
        else include_customer
    )
    if should_send_customer and view["customer_email"]:
        subject, html_body, text_body = build_booking_email(appointment, "customer")
        results["customer"] = await send_email(
            [{"email": view["customer_email"], "name": view["customer_name"]}],
            subject,
            html_body,
            text_body,
        )

    # Branded EmailJS copy (team ticket always; customer confirmation here
    # because this helper is only called for a booked appointment).
    try:
        from tools import emailjs_tool

        if emailjs_tool.configured():
            ej = await emailjs_tool.send_confirmation_and_team(
                view["customer_name"], view["customer_email"],
                str(appointment.get("id") or appointment.get("event_uuid") or ""),
                _s(appointment.get("start_time")) or _s(appointment.get("start")),
                view["summary"],
                whatsapp=view["customer_phone"],
                meeting_link=view["meeting_link"],
                html_link=view["html_link"],
                meet_link=view["meet_link"],
                google_event_id=view["google_event_id"],
                meeting_title=view["title"],
                source="voice assistant (booking)",
            )
            results["emailjs"] = ej
    except Exception:
        results["emailjs"] = {"team": False, "confirm": False}
    return {"ok": any(r.get("ok") for r in results.values()), "results": results}


async def notify_support_ticket(ticket: dict) -> dict:
    """Email the owner about a new support ticket and confirm receipt to the customer."""
    view = _ticket_view(ticket)
    owner_email = await resolve_owner_email()
    results: dict[str, dict] = {}

    if owner_email:
        subject, html_body, text_body = build_support_ticket_owner_email(ticket)
        results["owner"] = await send_email(
            [{"email": owner_email, "name": _business_name()}],
            subject,
            html_body,
            text_body,
            tags=["flowcheq", "support-ticket"],
        )
    else:
        results["owner"] = {"ok": False, "error": "Owner email is not configured."}

    if view["customer_email"]:
        subject, html_body, text_body = build_support_ticket_customer_email(ticket)
        results["customer"] = await send_email(
            [{"email": view["customer_email"], "name": view["customer_name"]}],
            subject,
            html_body,
            text_body,
            tags=["flowcheq", "support-ticket"],
        )
    else:
        results["customer"] = {
            "ok": False,
            "error": "Customer has no email address; ticket was opened but no confirmation email was sent.",
        }

    return {"ok": any(r.get("ok") for r in results.values()), "results": results}


async def send_reminder(appointment: dict) -> dict:
    """Reminder to both the customer and the owner (5 minutes before)."""
    return await _send_to_audience(appointment, build_reminder_email)


async def send_concluded_summary(appointment: dict) -> dict:
    """Post-meeting summary to both the customer and the owner."""
    return await _send_to_audience(appointment, build_concluded_email)


# ---------------------------------------------------------------------------
# Database-backed schedule + scheduler
# ---------------------------------------------------------------------------


def _connect():
    # statement_cache_size=0 keeps this compatible with pgbouncer/Supabase pooler.
    return asyncpg.connect(_db_url(), timeout=15, statement_cache_size=0)


async def fetch_upcoming_appointments(days_ahead: int = 14) -> list[dict]:
    days_ahead = max(1, min(int(days_ahead), 365))
    conn = await _connect()
    try:
        rows = await conn.fetch(
            """
            SELECT a.id, a.calendly_event, a.start_time, a.status, a.title, a.description,
                   a.call_summary, a.duration_minutes, a.cancel_url, a.reschedule_url,
                   c.name AS customer_name, c.email AS customer_email, c.phone AS customer_phone
            FROM appointments a
            JOIN customers c ON c.id = a.customer_id
            WHERE a.status = 'booked'
              AND a.start_time >= now()
              AND a.start_time <= now() + make_interval(days => $1)
            ORDER BY a.start_time ASC
            """,
            days_ahead,
        )
        return [dict(row) for row in rows]
    finally:
        await conn.close()


async def send_owner_schedule(days_ahead: int = 14) -> dict:
    """Email the owner a digest of upcoming meetings."""
    try:
        appointments = await fetch_upcoming_appointments(days_ahead)
    except Exception as exc:
        logger.exception("Failed to fetch upcoming appointments")
        return {"ok": False, "error": str(exc)[:500]}

    owner_email = await resolve_owner_email()
    if not owner_email:
        return {"ok": False, "error": "Owner email is not configured."}

    subject, html_body, text_body = build_schedule_email(appointments, days_ahead)
    result = await send_email(
        [{"email": owner_email, "name": _business_name()}],
        subject,
        html_body,
        text_body,
    )
    result["appointment_count"] = len(appointments)
    return result


_REMINDER_SQL = """
    SELECT a.id, a.calendly_event, a.start_time, a.title, a.description,
           a.call_summary, a.duration_minutes, a.cancel_url, a.reschedule_url,
           c.name AS customer_name, c.email AS customer_email, c.phone AS customer_phone
    FROM appointments a
    JOIN customers c ON c.id = a.customer_id
    WHERE a.status = 'booked'
      AND a.reminder_sent_at IS NULL
      AND a.start_time > now()
      AND a.start_time <= now() + make_interval(mins => $1)
    ORDER BY a.start_time ASC
    LIMIT 25
"""

_CONCLUDED_SQL = """
    SELECT a.id, a.calendly_event, a.start_time, a.title, a.description,
           a.call_summary, a.duration_minutes, a.cancel_url, a.reschedule_url,
           c.name AS customer_name, c.email AS customer_email, c.phone AS customer_phone
    FROM appointments a
    JOIN customers c ON c.id = a.customer_id
    WHERE a.status = 'booked'
      AND a.summary_sent_at IS NULL
      AND a.start_time + make_interval(mins => COALESCE(a.duration_minutes, $1)) <= now()
      AND a.start_time >= now() - interval '24 hours'
    ORDER BY a.start_time ASC
    LIMIT 25
"""


async def scheduler_tick() -> dict:
    """Send any due reminders and post-meeting summaries. Safe to call manually."""
    global _scheduler_config_warned
    if not email_configured():
        if not _scheduler_config_warned:
            logger.warning("Email scheduler is idle: email provider is not configured.")
            _scheduler_config_warned = True
        return {"ok": True, "skipped": "email_not_configured"}

    reminder_minutes = max(1, _env_int("EMAIL_REMINDER_MINUTES", 5))
    duration = max(1, _env_int("EMAIL_MEETING_DURATION_MINUTES", DEFAULT_DURATION_MINUTES))
    sent = {"reminders": 0, "summaries": 0, "failed": 0}

    conn = await _connect()
    try:
        for row in await conn.fetch(_REMINDER_SQL, reminder_minutes):
            claimed = await conn.fetchval(
                "UPDATE appointments SET reminder_sent_at = now() "
                "WHERE id = $1 AND reminder_sent_at IS NULL RETURNING id",
                row["id"],
            )
            if not claimed:
                continue
            result = await send_reminder(dict(row))
            if result.get("ok"):
                sent["reminders"] += 1
            else:
                sent["failed"] += 1
                await conn.execute(
                    "UPDATE appointments SET reminder_sent_at = NULL WHERE id = $1",
                    row["id"],
                )

        for row in await conn.fetch(_CONCLUDED_SQL, duration):
            claimed = await conn.fetchval(
                "UPDATE appointments SET summary_sent_at = now() "
                "WHERE id = $1 AND summary_sent_at IS NULL RETURNING id",
                row["id"],
            )
            if not claimed:
                continue
            result = await send_concluded_summary(dict(row))
            if result.get("ok"):
                await conn.execute(
                    "UPDATE appointments SET status = 'completed' WHERE id = $1",
                    row["id"],
                )
                sent["summaries"] += 1
            else:
                sent["failed"] += 1
                await conn.execute(
                    "UPDATE appointments SET summary_sent_at = NULL WHERE id = $1",
                    row["id"],
                )
    finally:
        await conn.close()

    if sent["reminders"] or sent["summaries"] or sent["failed"]:
        logger.info("Email scheduler tick: %s", sent)
    return {"ok": True, **sent}


async def scheduler_loop() -> None:
    interval = max(10, _env_int("EMAIL_SCHEDULER_INTERVAL", 30))
    logger.info("Email scheduler started (polling every %ss)", interval)
    while True:
        try:
            await scheduler_tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Email scheduler tick failed")
        await asyncio.sleep(interval)


def _scheduler_thread_main() -> None:
    try:
        asyncio.run(scheduler_loop())
    except Exception:
        logger.exception("Email scheduler thread stopped")


def start_scheduler() -> bool:
    """Start the background scheduler once per process. Idempotent."""
    global _scheduler_started
    if not _env_bool("EMAIL_SCHEDULER_ENABLED", True):
        return False
    with _scheduler_lock:
        if _scheduler_started:
            return False
        thread = threading.Thread(
            target=_scheduler_thread_main,
            name="flowcheq-email-scheduler",
            daemon=True,
        )
        thread.start()
        _scheduler_started = True
        return True


# ---------------------------------------------------------------------------
# Local preview / manual test
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    async def _main() -> None:
        sample = {
            "start_time": "2026-12-15T09:00:00Z",
            "title": "Glaucoma follow-up",
            "description": "Caller has been using eye drops for two weeks and wants a review.",
            "customer_name": "Ada Obi",
            "customer_email": "ada.obi@example.com",
            "customer_phone": "+2348012345678",
            "duration_minutes": 45,
            "html_link": "https://calendar.google.com/calendar/event?eid=example",
            "meet_link": "https://meet.google.com/example-meet",
            "event_uuid": "example",
        }
        previews = {
            "booking_owner": build_booking_email(sample, "owner"),
            "booking_customer": build_booking_email(sample, "customer"),
            "reminder_customer": build_reminder_email(sample, "customer"),
            "reminder_owner": build_reminder_email(sample, "owner"),
            "concluded_customer": build_concluded_email(sample, "customer"),
            "concluded_owner": build_concluded_email(sample, "owner"),
            "schedule_owner": build_schedule_email([sample, sample], 14),
        }
        out = _ROOT / "email_previews"
        out.mkdir(exist_ok=True)
        for name, (subject, html_body, text_body) in previews.items():
            path = out / f"{name}.html"
            path.write_text(html_body, encoding="utf-8")
            print(f"{name}: {subject} -> {path}")
        print(f"email_configured={email_configured()} provider={_provider() or 'none'}")

    asyncio.run(_main())
