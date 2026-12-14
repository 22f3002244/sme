from app import app, process_payment_jobs, purge_expired_recordings, utcnow
from models.database import SessionLocal


def handler(event, context):
    task = event.get("task") if isinstance(event, dict) else None
    if task == "proof_purge":
        with app.app_context():
            with SessionLocal.begin() as db:
                deleted = purge_expired_recordings(db, utcnow())
        return {"deleted_recordings": deleted}
    if task == "payment_reconciliation":
        return {"processed_refunds": process_payment_jobs()}
    raise ValueError("Unsupported scheduled task.")
