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
    calendly_event   TEXT UNIQUE,         -- scheduled event URI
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
