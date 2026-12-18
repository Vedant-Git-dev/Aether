ALTER TABLE pending_approvals ADD COLUMN IF NOT EXISTS telegram_card_enc BYTEA;
ALTER TABLE proactive_tasks ADD COLUMN IF NOT EXISTS telegram_card_enc BYTEA;
