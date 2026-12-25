"""Add admin access controls and audit/operations records to SQLite."""
import sys
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import inspect, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from models.database import engine


def migrate():
    if engine.dialect.name != "sqlite":
        raise RuntimeError("Use 007_admin_controls.sql for PostgreSQL.")
    if engine.url.database in (None, ":memory:"):
        raise RuntimeError("Set DATABASE_URL to an existing SQLite database file.")

    database_path = Path(engine.url.database)
    if not database_path.is_absolute():
        database_path = ROOT / database_path
    if not database_path.is_file():
        raise RuntimeError(f"SQLite database does not exist: {database_path}")

    with engine.begin() as connection:
        tables = set(inspect(connection).get_table_names())
        if "users" not in tables:
            print("No users table found; nothing to migrate.")
            return

        columns = {column["name"] for column in inspect(connection).get_columns("users")}
        seller_approval_column_added = "seller_approved" not in columns
        if seller_approval_column_added:
            connection.execute(text(
                "ALTER TABLE users ADD COLUMN seller_approved BOOLEAN NOT NULL DEFAULT 0"
            ))
        if "is_suspended" not in columns:
            connection.execute(text(
                "ALTER TABLE users ADD COLUMN is_suspended BOOLEAN NOT NULL DEFAULT 0"
            ))
        if seller_approval_column_added:
            connection.execute(text(
                "UPDATE users SET seller_approved = 1 "
                "WHERE phone IS NOT NULL AND upi_id IS NOT NULL AND cashfree_vendor_id IS NOT NULL"
            ))

        connection.exec_driver_sql("""
            CREATE TABLE IF NOT EXISTS admin_audit_logs (
                id CHAR(32) NOT NULL PRIMARY KEY,
                admin_id CHAR(32) NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                action VARCHAR(80) NOT NULL,
                target_type VARCHAR(40) NOT NULL,
                target_id VARCHAR(36) NOT NULL,
                reason TEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_admin_audit_logs_created_at "
            "ON admin_audit_logs(created_at)"
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_admin_audit_logs_admin_id_created_at "
            "ON admin_audit_logs(admin_id, created_at)"
        )
        connection.exec_driver_sql("""
            CREATE TABLE IF NOT EXISTS operational_events (
                id CHAR(32) NOT NULL PRIMARY KEY,
                source VARCHAR(40) NOT NULL,
                status VARCHAR(20) NOT NULL,
                summary VARCHAR(500) NOT NULL,
                reference VARCHAR(120),
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_operational_events_source_created_at "
            "ON operational_events(source, created_at)"
        )

    print("Added admin access controls and audit/operations tables.")


if __name__ == "__main__":
    migrate()
