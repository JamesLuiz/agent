"""Customer memory tool (Tool 2).

Stores customers, interaction history, and appointment records in Postgres.
Identity key: E.164 phone (voice/WhatsApp) with email as fallback.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import asyncpg
import phonenumbers
from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.local", override=False)

_pool: asyncpg.Pool | None = None


def _db_url() -> str:
    url = (os.environ.get("DATABASE_URL") or os.environ.get("DB_URL") or "").strip()
    if not url:
        raise RuntimeError(
            "DATABASE_URL (or DB_URL) is not set. Add your Supabase Postgres connection string to .env.local."
        )
    return url


async def pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        # Supabase's pooler runs pgbouncer in transaction mode, which cannot
        # keep server-side prepared statements across pooled transactions.
        _pool = await asyncpg.create_pool(
            _db_url(),
            min_size=1,
            max_size=5,
            statement_cache_size=0,
        )
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def _safe_str(val: object | None) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if type(val).__name__ == "MagicMock":
        return ""
    try:
        return str(val).strip()
    except Exception:
        return ""


def normalize_phone(raw: str | None, default_region: str = "NG") -> str | None:
    raw_s = _safe_str(raw)
    if not raw_s:
        return None
    # Ignore obvious placeholders/non-phone values.
    if raw_s.lower() in {"unknown", "none", "null", "n/a"}:
        return None
    try:
        num = phonenumbers.parse(raw_s, default_region)
        if phonenumbers.is_valid_number(num):
            return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)
    except Exception:
        # Includes NumberParseException and unexpected type issues.
        return None
    return None


async def get_or_create(
    phone: str | None = None,
    email: str | None = None,
    name: str | None = None,
) -> dict:
    phone = normalize_phone(phone)
    email_s = _safe_str(email).lower()
    email = email_s if email_s else None
    name_s = _safe_str(name)
    name = name_s if name_s else None
    if not phone and not email:
        raise ValueError("phone or email required")
    p = await pool()
    async with p.acquire() as c:
        row = await c.fetchrow(
            """
            SELECT * FROM customers
            WHERE ($1::text IS NOT NULL AND phone = $1)
               OR ($2::text IS NOT NULL AND email = $2)
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            phone,
            email,
        )
        if row:
            # Fill in missing identifiers/name when we learn them.
            row = await c.fetchrow(
                """UPDATE customers SET
                     phone = COALESCE(phone, $2),
                     email = COALESCE(email, $3),
                     name = COALESCE(name, $4),
                     updated_at = now()
                   WHERE id = $1 RETURNING *""",
                row["id"],
                phone,
                email,
                name,
            )
            return dict(row)
        row = await c.fetchrow(
            "INSERT INTO customers (phone, email, name) VALUES ($1, $2, $3) RETURNING *",
            phone,
            email,
            name,
        )
        return dict(row)


async def get_customer(customer_id: int) -> dict | None:
    p = await pool()
    async with p.acquire() as c:
        row = await c.fetchrow("SELECT * FROM customers WHERE id = $1", customer_id)
        return dict(row) if row else None


async def update_customer(
    customer_id: int,
    name: str | None = None,
    email: str | None = None,
    add_note: str | None = None,
) -> dict:
    p = await pool()
    async with p.acquire() as c:
        row = await c.fetchrow(
            """UPDATE customers SET
                 name = COALESCE($2, name),
                 email = COALESCE($3, email),
                 notes = CASE WHEN $4::text IS NULL OR btrim($4) = '' THEN notes
                              WHEN notes = '' THEN '- ' || btrim($4)
                              ELSE notes || E'\n- ' || btrim($4) END,
                 updated_at = now()
               WHERE id = $1 RETURNING *""",
            customer_id,
            name.strip() if name and name.strip() else None,
            email.strip().lower() if email and email.strip() else None,
            add_note,
        )
        if not row:
            raise ValueError(f"customer not found: {customer_id}")
        return dict(row)


async def log_interaction(customer_id: int, channel: str, summary: str) -> None:
    p = await pool()
    async with p.acquire() as c:
        await c.execute(
            "INSERT INTO interactions (customer_id, channel, summary) VALUES ($1, $2, $3)",
            customer_id,
            channel,
            summary.strip(),
        )


async def set_summary(customer_id: int, summary: str) -> None:
    p = await pool()
    async with p.acquire() as c:
        await c.execute(
            "UPDATE customers SET summary = $2, updated_at = now() WHERE id = $1",
            customer_id,
            summary.strip(),
        )


async def record_appointment(
    customer_id: int,
    calendly_event: str,
    start_time: str,
    cancel_url: str | None = None,
    reschedule_url: str | None = None,
    status: str = "booked",
    title: str = "Enquiry",
    description: str = "",
    duration_minutes: int = 45,
) -> None:
    p = await pool()
    start_dt = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
    title = _safe_str(title) or "Enquiry"
    description = _safe_str(description)
    try:
        duration = max(1, int(duration_minutes))
    except Exception:
        duration = 45
    async with p.acquire() as c:
        await c.execute(
            """INSERT INTO appointments (customer_id, calendly_event, start_time, status, cancel_url, reschedule_url, title, description, duration_minutes)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
               ON CONFLICT (calendly_event) DO UPDATE SET
                 customer_id = EXCLUDED.customer_id,
                 start_time = EXCLUDED.start_time,
                 status = EXCLUDED.status,
                 cancel_url = COALESCE(EXCLUDED.cancel_url, appointments.cancel_url),
                 reschedule_url = COALESCE(EXCLUDED.reschedule_url, appointments.reschedule_url),
                 title = CASE
                   WHEN EXCLUDED.title = 'Enquiry' AND appointments.title <> 'Enquiry'
                     THEN appointments.title
                   ELSE EXCLUDED.title
                 END,
                 description = CASE
                   WHEN btrim(EXCLUDED.description) = '' THEN appointments.description
                   ELSE EXCLUDED.description
                 END,
                 duration_minutes = EXCLUDED.duration_minutes,
                 reminder_sent_at = CASE
                   WHEN appointments.start_time IS DISTINCT FROM EXCLUDED.start_time THEN NULL
                   ELSE appointments.reminder_sent_at
                 END,
                 summary_sent_at = CASE
                   WHEN appointments.start_time IS DISTINCT FROM EXCLUDED.start_time THEN NULL
                   ELSE appointments.summary_sent_at
                 END""",
            customer_id,
            calendly_event,
            start_dt,
            status,
            cancel_url,
            reschedule_url,
            title,
            description,
            duration,
        )


async def get_appointment(calendly_event: str) -> dict | None:
    """Fetch one appointment by Calendly UUID or full scheduled-event URI."""
    key = _safe_str(calendly_event).rstrip("/").split("/")[-1]
    if not key:
        return None
    p = await pool()
    row = await p.fetchrow(
        """SELECT * FROM appointments
            WHERE calendly_event = $1 OR calendly_event LIKE '%/' || $1
            ORDER BY id DESC LIMIT 1""",
        key,
    )
    return dict(row) if row else None


async def set_appointment_call_summary(calendly_event: str, call_summary: str) -> None:
    """Attach the end-of-call summary to a booking (UUID or full Calendly URI)."""
    key = _safe_str(calendly_event).rstrip("/").split("/")[-1]
    summary = _safe_str(call_summary)
    if not key or not summary:
        return
    p = await pool()
    async with p.acquire() as c:
        await c.execute(
            """UPDATE appointments
                  SET call_summary = $2,
                      description = CASE WHEN btrim(description) = '' THEN $2 ELSE description END
                WHERE calendly_event = $1 OR calendly_event LIKE '%/' || $1""",
            key,
            summary,
        )


async def set_appointment_status(calendly_event: str, status: str) -> None:
    p = await pool()
    async with p.acquire() as c:
        await c.execute(
            "UPDATE appointments SET status = $2 WHERE calendly_event = $1",
            calendly_event,
            status,
        )


async def get_context(customer: dict, recent: int = 3) -> str:
    """Text block to inject into the agent's instructions."""
    if not customer or not customer.get("id"):
        return "# Caller context\nUnknown caller (no phone number or email on file). Ask for their name and email naturally."

    p = await pool()
    # Two pool.fetch calls run on separate connections; concurrent queries on a
    # single asyncpg connection are not allowed.
    last, appts = await asyncio.gather(
        p.fetch(
            """
            SELECT channel, summary, created_at
            FROM interactions
            WHERE customer_id = $1
            ORDER BY created_at DESC
            LIMIT $2
            """,
            customer["id"],
            recent,
        ),
        p.fetch(
            """
            SELECT start_time, calendly_event, status, title, description
            FROM appointments
            WHERE customer_id = $1
              AND status = 'booked'
              AND start_time > now()
            ORDER BY start_time ASC
            """,
            customer["id"],
        ),
    )

    lines = ["# Caller context"]
    lines.append(f"Name: {customer.get('name') or 'unknown'}")
    lines.append(f"Phone: {customer.get('phone') or 'unknown'}")
    lines.append(f"Email: {customer.get('email') or 'unknown'}")
    if customer.get("summary"):
        lines.append(f"History summary: {customer['summary']}")
    if customer.get("notes"):
        lines.append(f"Notes:\n{customer['notes']}")
    if last:
        lines.append("Recent interactions:")
        for r in last:
            created = r["created_at"]
            when = created.strftime("%Y-%m-%d") if created else "unknown date"
            lines.append(f"- {when} ({r['channel']}): {r['summary']}")
    if appts:
        lines.append("Upcoming appointments:")
        for a in appts:
            st = a["start_time"]
            when = st.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if st else "unknown time"
            title = _safe_str(a.get("title"))
            detail = f" — {title}" if title else ""
            lines.append(f"- {when}{detail}")
    if not customer.get("name"):
        lines.append("This is a new or unnamed caller. Ask for their name and email naturally.")
    return "\n".join(lines)


async def summarize_conversation(old_summary: str, transcript: str) -> tuple[str, str]:
    """Returns (this_interaction_summary, updated_rolling_summary) using Gemini."""
    from google import genai

    api_key = (os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        # Safe fallback: keep a short local summary without LLM.
        compact = " ".join(transcript.split())[:280]
        return (compact or "Conversation completed.", old_summary or compact)

    client = genai.Client(api_key=api_key)
    prompt = f"""Existing customer summary:
{old_summary or '(none)'}

New conversation transcript:
{transcript}

Return exactly two lines:
INTERACTION: <one or two sentences on this conversation, including any outcome or follow-up needed>
SUMMARY: <updated rolling summary of the customer, max 100 words>"""
    r = await client.aio.models.generate_content(model="gemini-2.5-flash", contents=prompt)
    text = (r.text or "").strip()
    inter = next((l[12:].strip() for l in text.splitlines() if l.startswith("INTERACTION:")), "")
    summ = next((l[8:].strip() for l in text.splitlines() if l.startswith("SUMMARY:")), "")
    if not inter:
        inter = " ".join(text.split())[:280] or "Conversation completed."
    if not summ:
        summ = old_summary or inter
    return inter, summ


if __name__ == "__main__":
    import asyncio

    async def main():
        try:
            c = await get_or_create(phone="08012345678", name="Test User")
            print("customer:", {k: c.get(k) for k in ["id", "phone", "email", "name"]})
            await log_interaction(c["id"], "voice", "Asked about pricing.")
            await set_summary(c["id"], "Interested in pricing. Prefers phone calls.")
            c = await get_customer(c["id"]) or c
            print(await get_context(c))
        finally:
            await close_pool()

    asyncio.run(main())



