ALTER TABLE provider_oauth_states ADD COLUMN owner_session_hash BYTEA
    CHECK (octet_length(owner_session_hash) = 32);
