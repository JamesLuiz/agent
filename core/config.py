import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env.local from project root (works when run from project root)
_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.local", override=False)

# Google Calendar + Sheets (service account; see tools/google_auth.py)
GOOGLE_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "")
GOOGLE_SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "")
GOOGLE_CALENDAR_ID = os.getenv("GOOGLE_CALENDAR_ID", "")
GOOGLE_SPREADSHEET_ID = os.getenv(
    "GOOGLE_SPREADSHEET_ID", "1Oqi3cNAFaPVcaq3d7Va0H68xqcQAkjWo0SEO6iaXYKk"
)
GOOGLE_SHEET_RANGE = os.getenv("GOOGLE_SHEET_RANGE", "Sheet1!A:Z")

# Database (Supabase Postgres). Accept DB_URL as an alias.
DATABASE_URL = os.getenv("DATABASE_URL", "") or os.getenv("DB_URL", "")

# LiveKit / Google (already used by agent.py)
LIVEKIT_URL = os.getenv("LIVEKIT_URL", "")
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY", "")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "")
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "")

# Defaults
DEFAULT_TIMEZONE = os.getenv("DEFAULT_TIMEZONE", "Asia/Dubai")
