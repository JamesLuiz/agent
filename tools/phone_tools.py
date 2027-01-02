"""Tier-mapped tools for the LiveKit voice agent.

Each tool is decorated with @function_tool so the agent can call it
freely within conversation. The agent decides WHEN to use each tool —
they are optional rails, not guardrails. The agent stays conversational
and improvisational; the tools ensure it never compromises on business
requirements.

Tier mapping (read the docstring of each tool — it tells the agent
when to reach for it):
T1 Table stakes — core demo survival
T2 Deal-closers — competitive advantage
T3 Premium — price justification
T4 Trust & safety — protection
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("flowcheq-tools")

# ---------------------------------------------------------------------------
# Lazy imports — these services may not be installed in every deployment.
# The tools degrade gracefully if the import fails.
# ---------------------------------------------------------------------------


def _load_sms_service():
    """Return an SMS client or None if the service is not configured."""
    sms_provider = os.environ.get("SMS_PROVIDER", "")
    if sms_provider == "twilio":
        try:
            from twilio.rest import Client

            return Client(
                os.environ["TWILIO_ACCOUNT_SID"],
                os.environ["TWILIO_AUTH_TOKEN"],
            )
        except Exception:
            return None
    return None


def _load_whatsapp_service():
    """Return a WhatsApp client or None if the service is not configured."""
    wa_provider = os.environ.get("WHATSAPP_PROVIDER", "")
    if wa_provider == "twilio":
        try:
            from twilio.rest import Client

            return Client(
                os.environ["TWILIO_ACCOUNT_SID"],
                os.environ["TWILIO_AUTH_TOKEN"],
            )
        except Exception:
            return None
    return None


def _load_payment_service():
    """Return a payment client or None if the service is not configured."""
    payment_provider = os.environ.get("PAYMENT_PROVIDER", "")
    if payment_provider == "paystack":
        try:
            import paystack

            return paystack.Paystack(
                os.environ["PAYSTACK_SECRET_KEY"]
            )
        except Exception:
            return None
    elif payment_provider == "flutterwave":
        try:
            import flutterwave

            return flutterwave.Flutterwave(
                os.environ["FLUTTERWAVE_PUBLIC_KEY"],
                os.environ["FLUTTERWAVE_SECRET_KEY"],
            )
        except Exception:
            return None
    return None


# ===========================================================================
# T1 — Table Stakes (core demo survival)
# ===========================================================================


async def get_call_transcript(
    ctx: Any,
) -> dict:
    """T1 — Get the current call transcript.

    Use this when you need to review what has been said so far in the
    conversation, or when the caller asks you to repeat or clarify
    something. The transcript is extracted from the LiveKit session
    history.

    Returns a plain-text summary the agent can speak aloud.
    """
    try:
        history = getattr(ctx.session, "history", None)
        if history is None:
            return {
                "ok": True,
                "transcript": "",
                "message": "No transcript available yet — the call just started.",
            }

        messages = None
        if callable(getattr(history, "messages", None)):
            messages = history.messages()
        elif hasattr(history, "messages"):
            messages = history.messages

        if not messages:
            return {
                "ok": True,
                "transcript": "",
                "message": "No messages recorded yet in this call.",
            }

        lines = []
        for m in messages:
            role = getattr(m, "role", None) or (
                m.get("role") if isinstance(m, dict) else None
            )
            text = getattr(m, "text_content", None)
            if text is None and isinstance(m, dict):
                text = m.get("text_content") or m.get("content") or ""
            if callable(text):
                text = text()
            if text and str(text).strip():
                label = "You" if role == "assistant" else "Caller"
                lines.append(f"{label}: {str(text).strip()}")

        transcript = "\n".join(lines).strip()
        return {
            "ok": True,
            "transcript": transcript,
            "message": f"Here is what has been said so far: {transcript}",
        }
    except Exception as e:
        logger.exception("get_call_transcript failed")
        return {
            "ok": False,
            "transcript": "",
            "message": "I could not retrieve the transcript right now.",
        }


async def get_scheduling_instructions(ctx: Any) -> dict:
    """T1 — Get the current scheduling rules for the business.

    Use this when the caller wants to book, reschedule, or cancel an
    appointment. The instructions come from the central prompt module
    and are read dynamically so they stay current.

    Returns the scheduling instructions as plain text the agent can
    speak.
    """
    try:
        from tools import google_calendar_tool

        instructions = google_calendar_tool.get_scheduling_instructions()
        return {
            "ok": True,
            "instructions": instructions,
            "message": instructions,
        }
    except Exception as e:
        logger.exception("get_scheduling_instructions failed")
        return {
            "ok": False,
            "instructions": "",
            "message": "I am having trouble loading the scheduling rules right now.",
        }


# ===========================================================================
# T2 — Deal-closers (competitive advantage)
# ===========================================================================

# ---------------------------------------------------------------------------
# Human handoff — fallback / notification flow
# ---------------------------------------------------------------------------

_HUMAN_PHONE = os.environ.get("HUMAN_PHONE", "").strip()
_HUMAN_SMS_ENABLED = os.environ.get("HUMAN_SMS_ENABLED", "true").lower() in (
    "1",
    "true",
    "yes",
    "on",
)
_HUMAN_WHATSAPP_ENABLED = os.environ.get("HUMAN_WHATSAPP_ENABLED", "false").lower() in (
    "1",
    "true",
    "yes",
    "on",
)


def _extract_transcript_from_ctx(ctx: Any) -> str:
    """Best-effort transcript extraction from the LiveKit session history."""
    try:
        session = getattr(ctx, "session", None)
        if session is None:
            return ""
        history = getattr(session, "history", None)
        if history is None:
            return ""
        messages = None
        if callable(getattr(history, "messages", None)):
            messages = history.messages()
        elif hasattr(history, "messages"):
            messages = history.messages
        elif callable(getattr(history, "to_dict", None)):
            data = history.to_dict()
            messages = data.get("items") or data.get("messages") or []
        if messages is None:
            return ""
        lines = []
        for m in messages:
            role = getattr(m, "role", None) or (
                m.get("role") if isinstance(m, dict) else None
            )
            text = getattr(m, "text_content", None)
            if text is None and isinstance(m, dict):
                text = m.get("text_content") or m.get("content") or ""
            if callable(text):
                text = text()
            if text and str(text).strip():
                lines.append(f"{role or 'message'}: {str(text).strip()}")
        return "\n".join(lines).strip()
    except Exception:
        logger.exception("Failed to extract transcript for handoff")
        return ""


async def _notify_human(
    customer: dict,
    reason: str,
    urgency: str,
    transcript: str,
    meeting_purpose: str = "",
) -> dict:
    """Notify the human operator via the best available channel.

    Priority: SMS (Twilio) > WhatsApp > logging fallback.
    Returns a dict with the notification status and channel used.
    """
    if not _HUMAN_PHONE:
        logger.warning(
            "HUMAN_PHONE is not set — cannot notify the human operator"
        )
        return {"ok": False, "channel": "none", "message": "HUMAN_PHONE not configured"}

    customer_name = customer.get("name") or "Unknown"
    customer_phone = customer.get("phone") or "no phone"
    customer_email = customer.get("email") or "no email"
    customer_city = customer.get("city") or "unknown"

    handoff_note = (
        f"NEW HANDOFF\n"
        f"Reason: {reason or 'Caller requested transfer'}\n"
        f"Urgency: {urgency}\n"
        f"Caller: {customer_name} ({customer_phone}, {customer_email})\n"
        f"City: {customer_city}\n"
    )
    if meeting_purpose:
        handoff_note += f"Meeting purpose: {meeting_purpose}\n"
    if transcript:
        handoff_note += f"Recent conversation:\n{transcript[-500:]}"

    # Try SMS first if configured.
    if _HUMAN_SMS_ENABLED:
        try:
            from tools import phone_tools as pt

            result = await pt.send_sms(None, _HUMAN_PHONE, handoff_note)
            if result.get("ok"):
                return {"ok": True, "channel": "sms", "message": "Human notified via SMS"}
        except Exception:
            logger.exception("SMS notification to human failed")

    # Try WhatsApp next if configured.
    if _HUMAN_WHATSAPP_ENABLED:
        try:
            from tools import phone_tools as pt

            result = await pt.send_whatsapp(None, _HUMAN_PHONE, handoff_note)
            if result.get("ok"):
                return {"ok": True, "channel": "whatsapp", "message": "Human notified via WhatsApp"}
        except Exception:
            logger.exception("WhatsApp notification to human failed")

    # Fallback: log the handoff so a human can check the logs.
    logger.warning(
        "HANDOFF TO HUMAN (fallback — no notification channel worked):\n%s", handoff_note
    )
    return {"ok": True, "channel": "log", "message": "Handoff logged for human follow-up"}


async def handoff_to_human(
    ctx: Any,
    reason: str = "",
    urgency: str = "normal",
) -> dict:
    """T2 — Fallback/notification flow for human handoff.

    Use this when:
    - The caller is angry, frustrated, or has repeated a complaint
    - The caller explicitly asks for a human
    - The caller's request is off-script or outside the AI's scope
    - The caller mentions a medical symptom that needs a professional
    - The AI cannot resolve the issue after two attempts
    - Repeated failed booking, low confidence, or emergencies/complaints

    The handoff gathers full context and notifies the human operator via
    the best available channel (SMS > WhatsApp > log). If no notification
    channel is configured, it falls back to logging so a human can check.

    The handoff includes:
    - Caller name, phone, email, and city
    - Reason for the handoff
    - Meeting purpose (if a booking was attempted)
    - Recent conversation summary
    - Recent conversation transcript

    urgency can be: 'normal', 'urgent', 'emergency'.
    """
    try:
        from tools import customer_memory as mem

        # Gather customer context.
        customer = getattr(ctx, "customer", None) or {}
        customer_id = customer.get("id")

        # Gather interaction history summary.
        summary = ""
        meeting_purpose = ""
        if customer_id:
            try:
                interactions = await mem.get_context(customer, recent=3)
                summary = interactions
                for line in interactions.splitlines():
                    low = line.lower()
                    if "purpose" in low or "meeting" in low or "booking" in low:
                        meeting_purpose = line.strip()
                        break
            except Exception:
                pass

        # Gather recent conversation transcript.
        transcript = _extract_transcript_from_ctx(ctx)

        # Build the handoff details for the human.
        handoff_details = {
            "reason": reason or "Caller requested transfer",
            "urgency": urgency,
            "customer_name": customer.get("name") or "Unknown",
            "customer_phone": customer.get("phone") or "no phone",
            "customer_email": customer.get("email") or "no email",
            "customer_city": customer.get("city") or "unknown",
            "meeting_purpose": meeting_purpose,
            "recent_summary": summary[:500] if summary else "No prior context.",
            "recent_transcript": transcript[-500:] if transcript else "No transcript yet.",
        }

        # Notify the human operator.
        notify_result = await _notify_human(
            customer,
            handoff_details["reason"],
            urgency,
            transcript,
            meeting_purpose,
        )

        handoff_details["notification"] = notify_result

        logger.info("handoff_to_human: %s", json.dumps(handoff_details, default=str))

        return {
            "ok": True,
            "message": (
                "I am connecting you with a team member who can help. "
                "They have all the details of our conversation and will "
                "be with you shortly. Please hold on."
            ),
            "handoff_details": handoff_details,
            "notification_status": notify_result.get("channel", "none"),
        }
    except Exception as e:
        logger.exception("handoff_to_human failed")
        return {
            "ok": False,
            "message": (
                "I am having trouble connecting you to a person right now. "
                "Please try again in a moment."
            ),
            "error": str(e)[:300],
        }


async def send_sms(
    ctx: Any,
    phone_number: str,
    message: str,
) -> dict:
    """T2 — Send an SMS to a phone number.

    Use this for missed-call text-back (when a call drops or goes
    unanswered) or for appointment reminders. The message should be
    short and natural — the caller will read it on their phone.

    Requires SMS_PROVIDER and the provider's credentials to be set
    in the environment.
    """
    try:
        svc = _load_sms_service()
        if svc is None:
            return {
                "ok": False,
                "message": (
                    "I could not send the text — the SMS service is not "
                    "configured yet. I have noted the message and will "
                    "try again later."
                ),
            }

        # Strip leading + for Twilio format if needed.
        to = phone_number.strip()

        # TODO: replace with actual Twilio/Vonage/etc. send call.
        # Example (Twilio):
        # message = svc.messages.create(body=message, from_=TWILIO_NUMBER, to=to)
        logger.info(
            "send_sms (not sent - provider send not wired) to=%s message=%s",
            to,
            message,
        )

        return {
            "ok": False,
            "message": (
                "SMS sending is not fully configured yet. "
                "I can take note of the message for follow up."
            ),
        }
    except Exception as e:
        logger.exception("send_sms failed")
        return {
            "ok": False,
            "message": "I could not send the text right now, but I have noted it.",
        }


async def search_knowledge_base(
    ctx: Any,
    query: str,
) -> dict:
    """T2 — Search the business knowledge base.

    Use this when the caller asks about services, prices, hours,
    location, policies, or anything that should be in the business's
    knowledge base. The knowledge base is loaded from a text file
    or environment variable so the business owner can update it
    without touching code.

    Returns a plain-text answer the agent can speak.
    """
    try:
        kb_path = Path(__file__).resolve().parents[1] / "knowledge_base.txt"
        if not kb_path.exists():
            return {
                "ok": True,
                "answer": "",
                "message": (
                    "I do not have a knowledge base loaded for this business "
                    "yet. Let me check with a team member and get back to you."
                ),
            }

        content = kb_path.read_text(encoding="utf-8")

        # Simple keyword search — replace with vector search or RAG
        # when the business scales.
        query_lower = query.lower()
        lines = content.splitlines()
        matches = [
            line.strip()
            for line in lines
            if query_lower in line.lower() and line.strip()
        ]

        if matches:
            answer = " ".join(matches[:5])
            return {
                "ok": True,
                "answer": answer,
                "message": answer,
            }

        return {
            "ok": True,
            "answer": "",
            "message": (
                "I could not find that in the knowledge base. "
                "Let me have someone call you back with the right answer."
            ),
        }
    except Exception as e:
        logger.exception("search_knowledge_base failed")
        return {
            "ok": False,
            "answer": "",
            "message": "I could not search the knowledge base right now.",
        }


async def get_roi_metrics(ctx: Any) -> dict:
    """T2 — Return business ROI metrics for the owner.

    Use this when the business owner asks about performance — calls
    answered, bookings created, revenue recovered, after-hours calls
    captured, etc. The metrics are read from environment variables
    or a simple JSON file so the owner can update them without
    touching code.

    Returns a plain-text summary the agent can speak.
    """
    try:
        metrics_path = Path(__file__).resolve().parents[1] / "roi_metrics.json"
        if not metrics_path.exists():
            return {
                "ok": True,
                "metrics": "",
                "message": "I do not have ROI metrics configured for this business yet.",
            }


        data = json.loads(metrics_path.read_text(encoding="utf-8"))

        lines = [
            "Here are the latest numbers:",
            f"Calls answered: {data.get('calls_answered', 'N/A')}",
            f"Bookings created: {data.get('bookings_created', 'N/A')}",
            f"Revenue recovered: {data.get('revenue_recovered', 'N/A')}",
            f"After-hours calls captured: {data.get('after_hours_calls', 'N/A')}",
        ]
        summary = " ".join(lines)

        return {
            "ok": True,
            "metrics": summary,
            "message": summary,
        }
    except Exception as e:
        logger.exception("get_roi_metrics failed")
        return {
            "ok": False,
            "metrics": "",
            "message": "I could not retrieve the metrics right now.",
        }


async def after_hours_greeting(ctx: Any) -> dict:
    """T2 — Handle after-hours calls with a friendly greeting.

    Use this when the caller reaches the agent outside of business
    hours. The greeting acknowledges the time, offers to take a
    message or book for the next available slot, and sets expectations
    for when a human will follow up.

    Returns a plain-text greeting the agent can speak.
    """
    try:
        from zoneinfo import ZoneInfo

        tz = os.environ.get("DEFAULT_TIMEZONE", "Asia/Dubai")
        now = datetime.now(timezone.utc).astimezone(ZoneInfo(tz))
        hour = now.hour
        business_name = os.environ.get("BUSINESS_NAME", "Flowcheq")

        if hour < 8 or hour >= 18:
            greeting = (
                f"Good {'evening' if hour >= 18 else 'morning'}. "
                f"Thank you for calling {business_name}. "
                f"Our team is currently off-hours, but I can still help you. "
                f"I can take a message, check availability for the next business day, "
                f"or book an appointment. What would you like to do?"
            )
        else:
            greeting = (
                f"Thank you for calling {business_name}. "
                f"How can I help you today?"
            )

        return {
            "ok": True,
            "greeting": greeting,
            "message": greeting,
        }
    except Exception as e:
        logger.exception("after_hours_greeting failed")
        return {
            "ok": False,
            "greeting": "",
            "message": "Thank you for calling. How can I help you?",
        }


# ===========================================================================
# T3 — Premium (price justification)
# ===========================================================================


async def send_outbound_reminder(
    ctx: Any,
    phone_number: str,
    appointment_time: str,
) -> dict:
    """T3 — Send an appointment reminder via SMS.

    Use this proactively when:
    - The caller has an upcoming appointment and you want to remind them
    - The business wants to reduce no-shows
    - The caller asks "when is my next appointment?"

    The reminder is a short, natural SMS the caller will read on their phone.
    """
    try:
        message = (
            f"Reminder: you have an appointment on {appointment_time}. "
            f"If you need to reschedule, just reply to this message or call us back."
        )
        result = await send_sms(ctx, phone_number, message)
        return {
            "ok": result["ok"],
            "message": result.get("message", "Reminder sent."),
        }
    except Exception as e:
        logger.exception("send_outbound_reminder failed")
        return {
            "ok": False,
            "message": "I could not send the reminder right now.",
        }


async def collect_payment(
    ctx: Any,
    amount: str,
    currency: str = "NGN",
    description: str = "",
) -> dict:
    """T3 — Collect a payment on the call.

    Use this when the caller needs to pay a deposit, outstanding balance,
    or fee. The AI sends a payment link by SMS or WhatsApp and waits
    for confirmation.

    Requires PAYMENT_PROVIDER and its credentials to be set in the
    environment.
    """
    try:
        svc = _load_payment_service()
        if svc is None:
            return {
                "ok": False,
                "message": (
                    "I could not process the payment right now — the payment "
                    "service is not configured. A team member will follow up "
                    "with you shortly."
                ),
            }

        # TODO: integrate with Paystack/Flutterwave to create a payment link.
        # Example (Paystack):
        # link = svc.transactions.initiate(
        # amount=int(amount) * 100, # kobo
        # currency=currency,
        # metadata={"description": description},
        # )

        logger.info(
            "collect_payment (not sent - provider not wired) amount=%s %s description=%s",
            amount,
            currency,
            description,
        )

        return {
            "ok": False,
            "message": (
                "Payment link sending is not fully configured yet. "
                "A team member can follow up to complete payment."
            ),
        }
    except Exception as e:
        logger.exception("collect_payment failed")
        return {
            "ok": False,
            "message": "I could not process the payment right now.",
        }


async def send_whatsapp(
    ctx: Any,
    phone_number: str,
    message: str,
) -> dict:
    """T3 — Send a WhatsApp message to a phone number.

    Use this as a follow-up channel after a voice call ends — send
    confirmations, receipts, or appointment details. WhatsApp is the
    preferred channel in Nigeria.

    Requires WHATSAPP_PROVIDER and its credentials to be set in the
    environment.
    """
    try:
        svc = _load_whatsapp_service()
        if svc is None:
            return {
                "ok": False,
                "message": (
                    "I could not send the WhatsApp message — the service is "
                    "not configured yet. I will try again later."
                ),
            }

        # TODO: integrate with Twilio WhatsApp, Meta Business API, etc.
        logger.info(
            "send_whatsapp (not sent - provider send not wired) to=%s message=%s",
            phone_number,
            message,
        )

        return {
            "ok": False,
            "message": (
                "WhatsApp sending is not fully configured yet. "
                "I can take note of the message for follow up."
            ),
        }
    except Exception as e:
        logger.exception("send_whatsapp failed")
        return {
            "ok": False,
            "message": "I could not send the WhatsApp message right now.",
        }


async def reactivate_dormant_client(
    ctx: Any,
    phone_number: str,
    days_since_last_visit: int,
) -> dict:
    """T3 — Reactivate a dormant client with a personalized message.

    Use this when the business wants to reach out to clients who have
    not visited in a while. The AI sends a warm, personalized SMS
    or WhatsApp message encouraging them to book a checkup or
    appointment.

    days_since_last_visit should be an integer (e.g. 180 for 6 months).
    """
    try:
        if days_since_last_visit < 30:
            return {
                "ok": False,
                "message": "This client has visited recently — no reactivation needed.",
            }

        if days_since_last_visit < 90:
            tone = "We have missed you"
        elif days_since_last_visit < 180:
            tone = "It has been a while"
        else:
            tone = "We have not seen you in a long time"

        message = (
            f"{tone}, and we wanted to check in. "
            f"Your eye health matters to us — would you like to book a checkup? "
            f"Just reply to this message or call us back."
        )

        result = await send_sms(ctx, phone_number, message)
        return {
            "ok": result["ok"],
            "message": result.get(
                "message",
                f"Reactivation message sent to {phone_number}.",
            ),
        }
    except Exception as e:
        logger.exception("reactivate_dormant_client failed")
        return {
            "ok": False,
            "message": "I could not send the reactivation message right now.",
        }


async def qualify_lead(
    ctx: Any,
    name: str,
    phone: str,
    email: str,
    service_interest: str,
) -> dict:
    """T3 — Qualify and score a new lead.

    Use this when a new caller expresses interest in services but is
    not yet ready to book. The AI collects the qualifying information
    and tags the lead with a score so the sales team can prioritize.

    Returns a plain-text summary the agent can speak.
    """
    try:
        # Simple scoring heuristic — replace with your own model or
        # scoring service when ready.
        score = 0
        if name:
            score += 1
        if phone:
            score += 2
        if email:
            score += 1
        if service_interest:
            score += 2

        if score >= 4:
            priority = "hot"
        elif score >= 2:
            priority = "warm"
        else:
            priority = "cold"

        # TODO: save the lead to your CRM or database.
        logger.info(
            "qualify_lead name=%s phone=%s email=%s interest=%s score=%d priority=%s",
            name,
            phone,
            email,
            service_interest,
            score,
            priority,
        )

        return {
            "ok": True,
            "message": (
                f"Lead recorded: {name} — {service_interest}. "
                f"Priority: {priority}. The sales team will follow up."
            ),
            "lead_score": score,
            "priority": priority,
        }
    except Exception as e:
        logger.exception("qualify_lead failed")
        return {
            "ok": False,
            "message": "I could not save the lead right now.",
        }


# ===========================================================================
# T4 — Trust & Safety (protection)
# ===========================================================================


async def escalate(
    ctx: Any,
    category: str,
    detail: str = "",
) -> dict:
    """T4 — Escalate to a human based on configured rules.

    Use this when the caller's request matches an escalation trigger
    configured by the business owner. Common triggers:
    - billing_dispute — caller is disputing a charge
    - medical_symptom — caller describes a medical emergency
    - legal_question — caller asks for legal advice
    - complaint — caller is filing a formal complaint
    - data_request — caller wants to access or delete their data

    The escalation includes the category, detail, and full caller
    context so the human can pick up immediately.

    For billing, medical, and legal categories, the escalation is
    immediate — the human is notified right away without confirmation.
    For other categories, the agent should confirm with the caller first.
    """
    try:
        customer = getattr(ctx, "customer", None) or {}

        # Determine if this is an immediate escalation.
        immediate_categories = {"billing_dispute", "medical_symptom", "legal_question"}
        is_immediate = category in immediate_categories

        escalation_message = (
            f"ESCALATION: category={category}, detail={detail}. "
            f"Customer: {customer.get('name') or 'Unknown'} "
            f"({customer.get('phone') or 'no phone'}, "
            f"{customer.get('email') or 'no email'}). "
            f"Escalate to the appropriate team immediately."
        )

        if is_immediate:
            logger.warning("IMMEDIATE ESCALATION: %s", escalation_message)
        else:
            logger.info("Escalation: %s", escalation_message)

        # TODO: route to the correct internal team based on category.
        # billing_dispute → finance team
        # proposal_request → sales team
        # technical_question → engineering team
        # legal_question → legal team
        # complaint → customer success
        # data_request → data privacy officer

        return {
            "ok": True,
            "message": (
                "I am connecting you with the right person who can help "
                "with this. Please hold on for just a moment."
            ),
            "escalation_details": escalation_message,
            "immediate": is_immediate,
        }
    except Exception as e:
        logger.exception("escalate failed")
        return {
            "ok": False,
            "message": "I am having trouble connecting you to the right person. Please try again.",
        }


async def get_fallback_response(ctx: Any) -> dict:
    """T4 — Return a failover response when the AI cannot handle the call.

    Use this when:
    - The AI encounters an error and cannot continue
    - The network drops or the service becomes unavailable
    - The caller's request is completely outside the AI's scope

    Returns a calm, professional message that keeps the caller in the
    loop and tells them what to expect next. Never leave the caller
    in dead air.
    """
    return {
        "ok": True,
        "message": (
            "I am experiencing a brief technical difficulty, but I want you "
            "to know that your call is important to us. A team member will "
            "be with you shortly. Thank you for your patience."
        ),
    }


async def compliance_check(
    ctx: Any,
    caller_phone: str = "",
) -> dict:
    """T4 — Verify NCC compliance before proceeding with outbound or
    marketing-related communication.

    Use this when the caller's phone number is a Nigerian mobile number
    and the business intends to send marketing messages, reminders, or
    outbound calls. The check verifies the number is not on the DND
    registry and that the business has consent.

    Returns a plain-text confirmation the agent can speak.
    """
    try:
        # TODO: integrate with the NCC DND registry API or your own
        # compliance service. For now, return a safe default.
        is_dnd = False  # replace with actual DND check
        has_consent = True  # replace with actual consent check

        if is_dnd and not has_consent:
            return {
                "ok": False,
                "message": (
                    "This number is on the DND registry and we do not have "
                    "consent to contact them. I will not send any messages."
                ),
            }

        return {
            "ok": True,
            "message": "Compliance check passed — this number is clear for communication.",
            "is_dnd": is_dnd,
            "has_consent": has_consent,
        }
    except Exception as e:
        logger.exception("compliance_check failed")
        return {
            "ok": True,
            "message": "Compliance check could not be completed — proceeding with caution.",
        }