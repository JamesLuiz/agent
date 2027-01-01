"""Append every incoming lead to a CSV output file.

Each lead (caller with contact details) is saved once to
LEADS_CSV (default: <project root>/leads.csv) with columns:
name, location, business, email, phone, appointment, qualified,
interest, channel.
"""
from __future__ import annotations

import csv
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

CSV_PATH = Path(os.environ.get("LEADS_CSV") or (_ROOT / "leads.csv"))

FIELDS = [
    "name",
    "location",
    "business",
    "email",
    "phone",
    "appointment",
    "qualified",
    "interest",
    "channel",
]

_seen: set[tuple[str, str, str]] = set()


def record_lead(
    name: str = "",
    location: str = "",
    business: str = "",
    email: str = "",
    phone: str = "",
    appointment: str = "",
    qualified: str = "no",
    interest: str = "",
    channel: str = "voice",
) -> dict | None:
    """Append a lead row. Returns the row, or None if already recorded."""
    name = (name or "").strip()
    email = (email or "").strip()
    phone = (phone or "").strip()
    key = (name.lower(), email.lower(), phone.lower())
    if key in _seen:
        return None
    _seen.add(key)
    row = {
        "name": name,
        "location": (location or "").strip(),
        "business": (business or "").strip(),
        "email": email,
        "phone": (phone or "").strip(),
        "appointment": (appointment or "").strip(),
        "qualified": (qualified or "no").strip() or "no",
        "interest": (interest or "").strip(),
        "channel": (channel or "voice").strip() or "voice",
    }
    try:
        exists = CSV_PATH.exists()
        with CSV_PATH.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            if not exists or f.tell() == 0:
                writer.writeheader()
            writer.writerow(row)
    except Exception:
        pass
    return row


if __name__ == "__main__":
    print(record_lead(name="Test Lead", email="t@example.com"))
