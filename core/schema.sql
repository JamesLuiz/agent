CREATE TABLE IF NOT EXISTS customers (
    id          BIGSERIAL PRIMARY KEY,
    phone       TEXT UNIQUE,              -- E.164, e.g. +2348012345678
    email       TEXT UNIQUE,
    name        TEXT,
    summary     TEXT NOT NULL DEFAULT '', -- rolling summary of all past conversations
    notes       TEXT NOT NULL DEFAULT '', -- facts: preferences, company, etc.
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (phone IS NOT NULL OR email IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS interactions (
    id           BIGSERIAL PRIMARY KEY,
    customer_id  BIGINT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    channel      TEXT NOT NULL,           -- voice | whatsapp | email | web
    summary      TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_interactions_customer ON interactions(customer_id, created_at DESC);

CREATE TABLE IF NOT EXISTS appointments (
    id               BIGSERIAL PRIMARY KEY,
    customer_id      BIGINT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    calendly_event   TEXT UNIQUE,         -- legacy column: Google event id for new rows (Calendly URI for old rows)
    google_event_id  TEXT,                -- Google Calendar event id
    html_link        TEXT,                -- Google Calendar event link
    meet_link        TEXT,                -- Google Meet join link
    start_time       TIMESTAMPTZ NOT NULL,
    status           TEXT NOT NULL DEFAULT 'booked',  -- booked | cancelled | completed | no_show
    cancel_url       TEXT,
    reschedule_url   TEXT,
    title            TEXT NOT NULL DEFAULT 'Enquiry',
    description      TEXT NOT NULL DEFAULT '',   -- summary captured at booking time
    call_summary     TEXT NOT NULL DEFAULT '',   -- summary captured when the call ends
    duration_minutes INT NOT NULL DEFAULT 45,
    reminder_sent_at TIMESTAMPTZ,                -- 5-minute reminder email marker
    summary_sent_at  TIMESTAMPTZ,                -- post-meeting summary email marker
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_appts_customer ON appointments(customer_id, start_time DESC);
-- Existing databases: add the Google columns (also ensured lazily in code).
ALTER TABLE appointments ADD COLUMN IF NOT EXISTS google_event_id TEXT;
ALTER TABLE appointments ADD COLUMN IF NOT EXISTS html_link TEXT;
ALTER TABLE appointments ADD COLUMN IF NOT EXISTS meet_link TEXT;

CREATE TABLE IF NOT EXISTS enquiries (
    id                   BIGSERIAL PRIMARY KEY,
    customer_id          BIGINT REFERENCES customers(id) ON DELETE SET NULL,
    reference_id         TEXT UNIQUE NOT NULL,  -- REQ-XXXXXXXX shared by DB row, sheet row and emails
    source               TEXT NOT NULL DEFAULT '',  -- voice assistant (website call) | (phone call)
    channel              TEXT NOT NULL DEFAULT '',  -- web | phone
    full_name            TEXT NOT NULL DEFAULT '',
    work_email           TEXT NOT NULL DEFAULT '',
    whatsapp             TEXT NOT NULL DEFAULT '',
    brokerage            TEXT NOT NULL DEFAULT '',
    agent_count          TEXT NOT NULL DEFAULT '',
    role                 TEXT NOT NULL DEFAULT '',
    interest             TEXT NOT NULL DEFAULT '',
    consent              BOOLEAN NOT NULL DEFAULT false,
    booking_status       TEXT NOT NULL DEFAULT '',  -- booked | no booking - team to follow up | booking failed - team to follow up
    meeting_time         TIMESTAMPTZ,
    meeting_link         TEXT NOT NULL DEFAULT '',
    google_event_id      TEXT NOT NULL DEFAULT '',
    conversation_summary TEXT NOT NULL DEFAULT '',
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_enquiries_created ON enquiries(created_at DESC);

CREATE TABLE IF NOT EXISTS support_tickets (
    id                   BIGSERIAL PRIMARY KEY,
    customer_id          BIGINT REFERENCES customers(id) ON DELETE SET NULL,
    customer_name        TEXT NOT NULL DEFAULT '',
    customer_email       TEXT NOT NULL DEFAULT '',
    customer_phone       TEXT NOT NULL DEFAULT '',
    issue                TEXT NOT NULL,
    conversation_summary TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'open',  -- open | in_review | resolved | closed
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_support_tickets_status_created ON support_tickets(status, created_at DESC);
