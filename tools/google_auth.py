"""Shared Google service-account authentication for Calendar + Sheets.

One service account is used for both APIs. The calendar and the spreadsheet
must be shared with the service account email (see .env.example), so no OAuth
consent screen or refresh-token dance is needed.

Credentials come from the first of these that is set:
  GOOGLE_SERVICE_ACCOUNT_JSON   raw service-account JSON (single line is fine)
  GOOGLE_SERVICE_ACCOUNT_FILE   path to the JSON key file
  GOOGLE_APPLICATION_CREDENTIALS  path to the JSON key file (standard name)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.local", override=False)

logger = logging.getLogger("flowcheq-google-auth")

CALENDAR_READONLY_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"

_credentials_cache: dict[tuple[str, ...], object] = {}
_token_cache: dict[tuple[str, ...], str] = {}


_sa_info_cache: dict | None = None
_sa_info_loaded = False


def _recover_multiline_json() -> dict | None:
    """Recover a pretty-printed service-account JSON pasted unquoted into .env.

    python-dotenv truncates an unquoted multi-line value at the first newline
    (and warns about the remaining lines), which would leave invalid JSON in
    GOOGLE_SERVICE_ACCOUNT_JSON. Re-read the env files and join the lines
    back together until the braces balance.
    """
    key = "GOOGLE_SERVICE_ACCOUNT_JSON="
    for fname in (".env", ".env.local"):
        path = _ROOT / fname
        if not path.exists():
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for i, line in enumerate(lines):
            if not line.strip().startswith(key):
                continue
            collected = line.strip()[len(key):].strip()
            depth = collected.count("{") - collected.count("}")
            j = i + 1
            while depth > 0 and j < len(lines):
                nxt = lines[j]
                stripped = nxt.strip()
                if stripped and "=" in stripped and not stripped.startswith((" ", "\t", '"', "{")):
                    # A new KEY= assignment before the JSON closed: give up.
                    head = stripped.split("=", 1)[0]
                    if head.replace("_", "A").isalnum() and head.isupper():
                        break
                collected += "\n" + nxt
                depth += nxt.count("{") - nxt.count("}")
                j += 1
            try:
                parsed = json.loads(collected)
                if isinstance(parsed, dict) and parsed.get("client_email"):
                    return parsed
            except Exception:
                return None
            return None
    return None


def _load_service_account_info() -> dict | None:
    global _sa_info_cache, _sa_info_loaded
    if _sa_info_loaded:
        return _sa_info_cache
    _sa_info_loaded = True
    raw = (os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
    if raw:
        if raw.startswith("{"):
            try:
                _sa_info_cache = json.loads(raw)
                return _sa_info_cache
            except Exception:
                recovered = _recover_multiline_json()
                if recovered:
                    _sa_info_cache = recovered
                    return _sa_info_cache
                logger.error(
                    "GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON (multi-line JSON in .env "
                    "must be single-line, quoted, or provided via GOOGLE_SERVICE_ACCOUNT_FILE)"
                )
                return None
        # Treat a non-JSON value as a file path.
        raw = ""
    path_value = (
        (os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE") or "").strip()
        or (os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
        or raw
    )
    if path_value:
        path = Path(path_value)
        if path.exists():
            try:
                _sa_info_cache = json.loads(path.read_text(encoding="utf-8"))
                return _sa_info_cache
            except Exception:
                logger.error("Could not read service account file %s", path)
                return None
        logger.error("Service account file not found: %s", path)
    return None


def configured() -> bool:
    """True when service-account credentials are available. Never logs values."""
    return _load_service_account_info() is not None


def service_account_email() -> str:
    info = _load_service_account_info() or {}
    return str(info.get("client_email") or "")


def _credentials_for(scopes: tuple[str, ...]):
    if scopes in _credentials_cache:
        return _credentials_cache[scopes]
    info = _load_service_account_info()
    if not info:
        return None
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_info(info, scopes=list(scopes))
    _credentials_cache[scopes] = creds
    return creds


async def access_token(scopes: list[str]) -> str | None:
    """Return a valid OAuth2 access token for the given scopes, or None."""
    key = tuple(scopes)
    if key in _token_cache:
        return _token_cache[key]
    creds = _credentials_for(key)
    if creds is None:
        return None

    def _refresh() -> str:
        from google.auth.transport.requests import Request

        creds.refresh(Request())
        return str(creds.token or "")

    try:
        token = await asyncio.to_thread(_refresh)
    except Exception:
        logger.exception("Failed to refresh Google service-account token")
        return None
    if not token:
        return None
    _token_cache[key] = token
    return token
