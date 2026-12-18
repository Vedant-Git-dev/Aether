CREATE TABLE IF NOT EXISTS audit_pending (
    id BIGSERIAL PRIMARY KEY,
    actor TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    decision TEXT NOT NULL,
    rules_matched TEXT NOT NULL,
    params_digest TEXT NOT NULL,
    outcome TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);
