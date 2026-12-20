CREATE TABLE IF NOT EXISTS whatsapp_prompts (
    id UUID PRIMARY KEY,
    link_id BIGINT NOT NULL REFERENCES whatsapp_links(id) ON DELETE CASCADE,
    approval_id BIGINT UNIQUE REFERENCES pending_approvals(id) ON DELETE CASCADE,
    task_id BIGINT UNIQUE REFERENCES proactive_tasks(id) ON DELETE CASCADE,
    lookup_token BYTEA NOT NULL UNIQUE,
    token_version TEXT NOT NULL,
    record_enc BYTEA NOT NULL,
    key_version TEXT NOT NULL,
    CHECK (num_nonnulls(approval_id, task_id) = 1)
);
