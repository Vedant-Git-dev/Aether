-- Original bytes and derivatives share the asset lifetime. No filenames,
-- text, timestamps from recordings, or people in searchable SQL columns.
CREATE TABLE IF NOT EXISTS media_pieces (
    media_id bigint NOT NULL REFERENCES media_blobs(id) ON DELETE CASCADE,
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    bytes_enc bytea NOT NULL,
    PRIMARY KEY(media_id, ordinal)
);
CREATE TABLE IF NOT EXISTS media_segments (
    media_id bigint NOT NULL REFERENCES media_blobs(id) ON DELETE CASCADE,
    ordinal integer NOT NULL,
    body_enc bytea NOT NULL,
    PRIMARY KEY(media_id,ordinal)
);
CREATE TABLE IF NOT EXISTS media_jobs (
    media_id bigint PRIMARY KEY REFERENCES media_blobs(id) ON DELETE CASCADE,
    attempts integer NOT NULL DEFAULT 0,
    ready_at timestamptz DEFAULT now(),
    report_enc bytea,
    search_enc bytea,
    pinned boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS media_pending ON media_jobs(ready_at) WHERE ready_at IS NOT NULL;
INSERT INTO media_jobs(media_id) SELECT id FROM media_blobs ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS media_sources (
    event_id bigint NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    media_id bigint NOT NULL REFERENCES media_blobs(id) ON DELETE CASCADE,
    PRIMARY KEY(event_id,media_id)
);
CREATE INDEX IF NOT EXISTS media_source_lookup ON media_sources(media_id);
