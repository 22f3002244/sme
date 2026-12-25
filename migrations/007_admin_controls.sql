-- Add admin-controlled seller access and durable admin/operations history.
BEGIN;

ALTER TABLE users ADD COLUMN seller_approved BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE users ADD COLUMN is_suspended BOOLEAN NOT NULL DEFAULT FALSE;

UPDATE users
SET seller_approved = TRUE
WHERE phone IS NOT NULL
  AND upi_id IS NOT NULL
  AND cashfree_vendor_id IS NOT NULL;

CREATE TABLE admin_audit_logs (
    id UUID PRIMARY KEY,
    admin_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    action VARCHAR(80) NOT NULL,
    target_type VARCHAR(40) NOT NULL,
    target_id VARCHAR(36) NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_admin_audit_logs_created_at ON admin_audit_logs(created_at);
CREATE INDEX ix_admin_audit_logs_admin_id_created_at
    ON admin_audit_logs(admin_id, created_at);

CREATE TABLE operational_events (
    id UUID PRIMARY KEY,
    source VARCHAR(40) NOT NULL,
    status VARCHAR(20) NOT NULL,
    summary VARCHAR(500) NOT NULL,
    reference VARCHAR(120),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_operational_events_source_created_at
    ON operational_events(source, created_at);

COMMIT;
