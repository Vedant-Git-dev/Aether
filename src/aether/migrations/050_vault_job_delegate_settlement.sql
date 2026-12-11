ALTER TABLE vault_job ADD COLUMN delegate_settled BOOLEAN NOT NULL DEFAULT false;

CREATE INDEX vault_job_delegate_settlement_idx ON vault_job (vault_id, parent_sequence, updated_at)
    WHERE phase IN ('complete', 'review') AND NOT delegate_settled;
