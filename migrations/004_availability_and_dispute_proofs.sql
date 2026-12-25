-- Apply once to an existing PostgreSQL database before deploying the availability flow.
BEGIN;

ALTER TABLE orders DROP CONSTRAINT IF EXISTS ck_orders_orderstatus;
ALTER TABLE orders ADD CONSTRAINT ck_orders_orderstatus CHECK (
    status IN (
        'awaiting_availability',
        'pending_payment',
        'awaiting_transfer',
        'awaiting_confirmation',
        'payout_pending',
        'completed',
        'disputed',
        'refunded',
        'cancelled'
    )
);

ALTER TABLE transfer_proofs
    ADD COLUMN IF NOT EXISTS uploaded_by VARCHAR(32) NOT NULL DEFAULT 'seller';
ALTER TABLE transfer_proofs
    ADD COLUMN IF NOT EXISTS kind VARCHAR(32) NOT NULL DEFAULT 'image';

UPDATE transfer_proofs
SET kind = CASE
        WHEN lower(storage_key) ~ '\.(mp4|m4v|mov|avi|ogg|ogv|webm|mkv)$' THEN 'video'
        WHEN lower(storage_key) ~ '\.(pdf)$' THEN 'pdf'
        ELSE 'image'
    END;

ALTER TABLE transfer_proofs
    ADD CONSTRAINT ck_transfer_proofs_proofuploader
    CHECK (uploaded_by IN ('seller', 'buyer'));
ALTER TABLE transfer_proofs
    ADD CONSTRAINT ck_transfer_proofs_proofkind
    CHECK (kind IN ('video', 'image', 'pdf'));

COMMIT;
