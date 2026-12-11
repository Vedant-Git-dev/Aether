ALTER TABLE vault_ingress_receipt ADD COLUMN IF NOT EXISTS conversation_token BYTEA
    CHECK (conversation_token IS NULL OR octet_length(conversation_token) = 32);

CREATE INDEX IF NOT EXISTS vault_ingress_receipt_conversation_idx
    ON vault_ingress_receipt (vault_id, conversation_token, arrival) WHERE state = 'queued';
