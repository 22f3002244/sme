
from sqlalchemy import text

from background_jobs import (
    process_payment_jobs,
    purge_expired_recordings,
    utcnow,
)
from models import services
from models.database import SessionLocal
from storage import _s3_client, S3_BUCKET


def handler(event, context):
    task = event.get("task") if isinstance(event, dict) else None

    if task == "health_check":
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))

        if not S3_BUCKET:
            raise RuntimeError("S3_BUCKET is not configured.")

        _s3_client().head_bucket(Bucket=S3_BUCKET)

        return {
            "database": "connected",
            "s3": "connected",
        }

    if task == "proof_purge":
        try:
            with SessionLocal.begin() as db:
                deleted = purge_expired_recordings(db, utcnow())
        except Exception:
            with SessionLocal.begin() as db:
                services.record_operational_event(
                    db, "proof_purge", "failed",
                    "Proof purge failed; see Lambda logs.",
                )
            raise
        with SessionLocal.begin() as db:
            services.record_operational_event(
                db, "proof_purge", "success",
                f"Proof purge completed; {deleted} recordings removed.",
            )

        return {"deleted_recordings": deleted}

    if task == "payment_reconciliation":
        return {"processed_refunds": process_payment_jobs()}

    raise ValueError("Unsupported scheduled task.")
