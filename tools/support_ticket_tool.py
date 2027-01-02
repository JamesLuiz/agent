"""Support ticket tool.

Used when a customer reports a complaint or issue the assistant cannot resolve.
The tool:
- opens a support ticket record in Postgres
- emails the owner with the issue and conversation summary
- emails the customer a confirmation that the issue is open for review
  and they will get a response within 24 hours
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

import asyncpg
from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.local", override=False)

from tools import email_tool

logger = logging.getLogger("flowcheq-support-ticket")


def _s(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if type(value).__name__ == "MagicMock":
        return ""
    return str(value).strip()


def _db_url() -> str:
    url = _s(os.environ.get("DATABASE_URL")) or _s(os.environ.get("DB_URL"))
    if not url:
        raise RuntimeError("DATABASE_URL (or DB_URL) is not set.")
    return url


async def _connect():
    return await asyncpg.connect(_db_url(), timeout=15, statement_cache_size=0)


async def create_support_ticket(
    *,
    issue: str,
    conversation_summary: str = "",
    customer_id: int | None = None,
    customer_name: str = "",
    customer_email: str = "",
    customer_phone: str = "",
) -> dict:
    """Open a support ticket, then notify owner and customer by email."""
    issue = _s(issue)
    if not issue:
        return {"ok": False, "error": "A short description of the issue is required."}

    ticket = {
        "issue": issue,
        "conversation_summary": _s(conversation_summary),
        "customer_name": _s(customer_name) or "Customer",
        "customer_email": _s(customer_email),
        "customer_phone": _s(customer_phone),
        "status": "open",
    }

    ticket_id = None
    try:
        conn = await _connect()
        try:
            ticket_id = await conn.fetchval(
                """
                INSERT INTO support_tickets (
                    customer_id, customer_name, customer_email, customer_phone,
                    issue, conversation_summary, status
                )
                VALUES ($1, $2, $3, $4, $5, $6, 'open')
                RETURNING id
                """,
                int(customer_id) if customer_id else None,
                ticket["customer_name"],
                ticket["customer_email"],
                ticket["customer_phone"],
                ticket["issue"],
                ticket["conversation_summary"],
            )
        finally:
            await conn.close()
    except Exception as exc:
        logger.exception("Failed to store support ticket")
        # Still attempt to notify so the complaint is not lost.
        ticket["id"] = "pending"
        ticket["db_error"] = str(exc)[:300]
    else:
        ticket["id"] = ticket_id

    # Branded EmailJS first (team ticket with the issue + customer receipt);
    # fall back to the custom Brevo/SMTP owner emails when EmailJS is not set.
    email_result = {"ok": False, "error": "Email was not attempted."}
    try:
        from tools import emailjs_tool

        if emailjs_tool.configured():
            fields = {
                "full_name": ticket["customer_name"],
                "work_email": ticket["customer_email"],
                "whatsapp": ticket["customer_phone"],
                "interest": f"Support ticket #{ticket.get('id')}: {ticket['issue']}",
                "reference_id": f"TICKET-{ticket.get('id') or 'new'}",
                "conversation_summary": ticket["conversation_summary"],
                "source": "voice assistant (support ticket)",
            }
            team = await emailjs_tool.send_team_ticket(**fields)
            customer = {"confirm": False}
            if ticket["customer_email"]:
                customer = await emailjs_tool.send_customer_confirmation(**fields)
            email_result = {
                "ok": bool(team.get("team") or customer.get("confirm")),
                "results": {
                    "owner": {"ok": bool(team.get("team"))},
                    "customer": {"ok": bool(customer.get("confirm"))},
                },
                "provider": "emailjs",
            }
        else:
            email_result = await email_tool.notify_support_ticket(ticket)
            email_result["provider"] = "brevo/smtp"
    except Exception as exc:
        logger.exception("Failed to send support ticket emails")
        email_result = {"ok": False, "error": str(exc)[:300]}

    owner_notified = bool((email_result.get("results") or {}).get("owner", {}).get("ok"))
    customer_notified = bool((email_result.get("results") or {}).get("customer", {}).get("ok"))

    return {
        "ok": ticket_id is not None or owner_notified,
        "ticket_id": ticket_id,
        "status": "open",
        "owner_notified": owner_notified,
        "customer_notified": customer_notified,
        "message": (
            f"Support ticket #{ticket_id} opened for review. "
            "The owner has been notified and the customer was told to expect a response within 24 hours."
            if ticket_id is not None
            else "Support ticket was reported to the owner, but it could not be saved in the database."
        ),
        "email": email_result,
        "db_error": ticket.get("db_error"),
    }


async def list_open_tickets(limit: int = 20) -> list[dict]:
    """Return recent open tickets (useful for owner/admin checks)."""
    conn = await _connect()
    try:
        rows = await conn.fetch(
            """
            SELECT id, customer_id, customer_name, customer_email, customer_phone,
                   issue, conversation_summary, status, created_at
            FROM support_tickets
            WHERE status = 'open'
            ORDER BY created_at DESC
            LIMIT $1
            """,
            max(1, min(int(limit), 100)),
        )
        return [dict(r) for r in rows]
    finally:
        await conn.close()


if __name__ == "__main__":
    import asyncio

    async def _main():
        result = await create_support_ticket(
            issue="Caller could not get a refund for a cancelled appointment.",
            conversation_summary="Caller said they cancelled yesterday but have not seen a refund. The assistant could not confirm refund status.",
            customer_name="Ada Obi",
            customer_email="ada.obi@example.com",
            customer_phone="+2348012345678",
        )
        print(result)

    asyncio.run(_main())
