-- Pairing and scoped-session bookkeeping. Only hashes, opaque identifiers and
-- timestamps live here; the ticket, challenge secret, intent id and bearer are
-- never stored in the clear.

ALTER TABLE vault_ticket ADD COLUMN IF NOT EXISTS origin text;
ALTER TABLE vault_ticket ADD COLUMN IF NOT EXISTS server_kid text;

ALTER TABLE vault_challenge ADD COLUMN IF NOT EXISTS epoch bigint NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS vault_panel_intent (
  intent_hash bytea PRIMARY KEY,
  vault_id bytea NOT NULL,
  epoch bigint NOT NULL,
  challenge_hash bytea NOT NULL,
  state text NOT NULL DEFAULT 'pending'
    CHECK (state IN ('pending', 'consented', 'consumed')),
  expires_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS vault_panel_intent_expiry
  ON vault_panel_intent (expires_at);

CREATE TABLE IF NOT EXISTS vault_ws_ticket (
  ticket_hash bytea PRIMARY KEY,
  session_hash bytea NOT NULL,
  vault_id bytea NOT NULL,
  epoch bigint NOT NULL,
  origin text NOT NULL,
  expires_at timestamptz NOT NULL,
  consumed_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS vault_ws_ticket_expiry
  ON vault_ws_ticket (expires_at);