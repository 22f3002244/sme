"""Upgrade an existing reverse-marketplace SQLite database for availability and proofs."""
import sys
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import inspect, text
from sqlalchemy.schema import CreateIndex, CreateTable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from models.database import engine
from models.models import Base, Order, ProofRecording


TEMP_TABLE = "orders_availability_upgrade"
TEMP_PROOF_TABLE = "proof_recordings_quote_upgrade"


def migrate():
    if engine.dialect.name != "sqlite":
        raise RuntimeError("Use 004_availability_and_dispute_proofs.sql for PostgreSQL.")
    if engine.url.database in (None, ":memory:"):
        raise RuntimeError("Set DATABASE_URL to an existing SQLite database file.")

    database_path = Path(engine.url.database)
    if not database_path.is_absolute():
        database_path = ROOT / database_path
    if not database_path.is_file():
        raise RuntimeError(f"SQLite database does not exist: {database_path}")

    with engine.connect() as connection:
        tables = set(inspect(connection).get_table_names())
        if "orders" not in tables:
            print("No orders table found; nothing to migrate.")
            return

        order_sql = connection.scalar(text(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'orders'"
        ))
        order_columns = {
            column["name"] for column in inspect(connection).get_columns("orders")
        }
        expected_order_columns = {column.name for column in Order.__table__.columns}
        legacy_orders = "listing_id" in order_columns and "quote_id" not in order_columns
        if legacy_orders:
            order_count = connection.scalar(text("SELECT count(*) FROM orders"))
            if order_count:
                raise RuntimeError(
                    "The legacy listing-based orders table contains records. "
                    "No changes were made because those orders cannot be mapped safely "
                    "to buyer asks and seller quotes automatically."
                )
            order_migration_needed = True
        elif "awaiting_availability" in (order_sql or "").casefold():
            if order_columns != expected_order_columns:
                raise RuntimeError(
                    "The orders table has awaiting_availability but unexpected columns."
                )
            order_migration_needed = False
        else:
            if order_columns != expected_order_columns:
                raise RuntimeError("The orders table columns do not match this application version.")
            order_migration_needed = True

        proof_recording_migration_needed = False
        if "proof_recordings" in tables:
            proof_recording_columns = {
                column["name"]
                for column in inspect(connection).get_columns("proof_recordings")
            }
            expected_proof_recording_columns = {
                column.name for column in ProofRecording.__table__.columns
            }
            if "listing_id" in proof_recording_columns and "quote_id" not in proof_recording_columns:
                proof_recording_count = connection.scalar(
                    text("SELECT count(*) FROM proof_recordings")
                )
                if proof_recording_count:
                    raise RuntimeError(
                        "The legacy listing-based proof_recordings table contains records. "
                        "No changes were made because those proofs cannot be mapped safely "
                        "to seller quotes automatically."
                    )
                proof_recording_migration_needed = True
            elif proof_recording_columns != expected_proof_recording_columns:
                raise RuntimeError(
                    "The proof_recordings table columns do not match this application version."
                )

        proof_columns = set()
        if "transfer_proofs" in tables:
            proof_columns = {
                column["name"] for column in inspect(connection).get_columns("transfer_proofs")
            }
            expected_proof_columns = {
                "id", "order_id", "storage_key", "courier_tracking", "created_at",
                "uploaded_by", "kind",
            }
            if not proof_columns.issubset(expected_proof_columns):
                raise RuntimeError("The transfer_proofs table has unexpected columns.")

        if (not order_migration_needed and not proof_recording_migration_needed
                and proof_columns.issuperset({"uploaded_by", "kind"})):
            print("Availability and proof columns are already migrated.")
            return
        if order_migration_needed and TEMP_TABLE in tables:
            raise RuntimeError(f"Found an existing {TEMP_TABLE} table; inspect before retrying.")
        if proof_recording_migration_needed and TEMP_PROOF_TABLE in tables:
            raise RuntimeError(
                f"Found an existing {TEMP_PROOF_TABLE} table; inspect before retrying."
            )

        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                if "transfer_proofs" in tables:
                    if "uploaded_by" not in proof_columns:
                        connection.exec_driver_sql(
                            "ALTER TABLE transfer_proofs ADD COLUMN uploaded_by VARCHAR(32) "
                            "NOT NULL DEFAULT 'seller' "
                            "CHECK (uploaded_by IN ('seller', 'buyer'))"
                        )
                    kind_migration_needed = "kind" not in proof_columns
                    if kind_migration_needed:
                        connection.exec_driver_sql(
                            "ALTER TABLE transfer_proofs ADD COLUMN kind VARCHAR(32) "
                            "NOT NULL DEFAULT 'image' CHECK (kind IN ('video', 'image', 'pdf'))"
                        )
                    if kind_migration_needed:
                        connection.exec_driver_sql("""
                        UPDATE transfer_proofs
                        SET kind = CASE
                                WHEN lower(storage_key) GLOB '*.mp4'
                                  OR lower(storage_key) GLOB '*.m4v'
                                  OR lower(storage_key) GLOB '*.mov'
                                  OR lower(storage_key) GLOB '*.avi'
                                  OR lower(storage_key) GLOB '*.ogg'
                                  OR lower(storage_key) GLOB '*.ogv'
                                  OR lower(storage_key) GLOB '*.webm'
                                  OR lower(storage_key) GLOB '*.mkv' THEN 'video'
                                WHEN lower(storage_key) GLOB '*.pdf' THEN 'pdf'
                                ELSE 'image'
                            END
                        """)

                if order_migration_needed:
                    if legacy_orders:
                        connection.exec_driver_sql("DROP TABLE orders")
                        connection.execute(CreateTable(Order.__table__))
                    else:
                        replacement = Order.__table__.to_metadata(
                            Base.metadata, name=TEMP_TABLE
                        )
                        connection.execute(CreateTable(replacement))
                        quoted_columns = ", ".join(
                            connection.dialect.identifier_preparer.quote(column.name)
                            for column in Order.__table__.columns
                        )
                        connection.exec_driver_sql(
                            f"INSERT INTO {TEMP_TABLE} ({quoted_columns}) "
                            f"SELECT {quoted_columns} FROM orders"
                        )
                        connection.exec_driver_sql("DROP TABLE orders")
                        connection.exec_driver_sql(
                            f"ALTER TABLE {TEMP_TABLE} RENAME TO orders"
                        )
                    for index in Order.__table__.indexes:
                        connection.execute(CreateIndex(index))

                if proof_recording_migration_needed:
                    connection.exec_driver_sql("DROP TABLE proof_recordings")
                    connection.execute(CreateTable(ProofRecording.__table__))
                    for index in ProofRecording.__table__.indexes:
                        connection.execute(CreateIndex(index))

                if connection.exec_driver_sql("PRAGMA foreign_key_check").all():
                    raise RuntimeError("SQLite foreign key validation failed.")
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()

    print("Migrated SQLite order status and transfer proof metadata.")


if __name__ == "__main__":
    migrate()
