import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env.local from project root (works when run from project root)
_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(_ROOT / ".env")
load_dotenv(_ROOT / ".env.local", override=False)

# Calendly
CALENDLY_TOKEN = os.getenv("CALENDLY_TOKEN", "")
CALENDLY_EVENT_TYPE_URI = os.getenv("CALENDLY_EVENT_TYPE_URI", "")

# Database (Supabase Postgres). Accept DB_URL as an alias.
DATABASE_URL = os.getenv("DATABASE_URL", "") or os.getenv("DB_URL", "")

# LiveKit / Google (already used by agent.py)
LIVEKIT_URL = os.getenv("LIVEKIT_URL", "")
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY", "")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "")
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "")

# Defaults
DEFAULT_TIMEZONE = os.getenv("DEFAULT_TIMEZONE", "Africa/Lagos")
