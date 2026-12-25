-- Apply once to an existing PostgreSQL database to add the proof_recordings table.
-- Requires the listings table to already exist.

CREATE TABLE IF NOT EXISTS proof_recordings (
    id UUID NOT NULL,
    listing_id UUID NOT NULL,
    storage_key VARCHAR(500) NOT NULL,
    sha256 VARCHAR(64) NOT NULL,
    size_bytes BIGINT NOT NULL,
    purge_after TIMESTAMP WITH TIME ZONE,
    purged_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_proof_recordings PRIMARY KEY (id),
    CONSTRAINT fk_proof_recordings_listing_id_listings FOREIGN KEY (listing_id) REFERENCES listings (id) ON DELETE RESTRICT,
    CONSTRAINT uq_proof_recordings_sha256 UNIQUE (sha256)
);

CREATE INDEX IF NOT EXISTS ix_proof_recordings_listing_id ON proof_recordings (listing_id);
