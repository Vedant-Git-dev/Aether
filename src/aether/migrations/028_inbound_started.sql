-- Existing receipts may have triggered effects. Only new, unclaimed receipts can resume.
ALTER TABLE inbound_messages ADD COLUMN IF NOT EXISTS started boolean NOT NULL DEFAULT true;
