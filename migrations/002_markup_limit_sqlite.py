"""Upgrade the markup checks in an existing SQLite database."""
import sys
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import inspect, text
from sqlalchemy.schema import CreateIndex, CreateTable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from models.database import engine
from models.models import Base, Listing


TEMP_TABLE = "listings_markup_upgrade"


def migrate():
    if engine.dialect.name != "sqlite":
        raise RuntimeError("Use 002_markup_limit.sql for PostgreSQL databases.")
    if engine.url.database in (None, ":memory:"):
        raise RuntimeError("Set DATABASE_URL to an existing SQLite database file.")

    database_path = Path(engine.url.database)
    if not database_path.is_absolute():
        database_path = ROOT / database_path
    if not database_path.is_file():
        raise RuntimeError(f"SQLite database does not exist: {database_path}")

    with engine.connect() as connection:
        table_sql = connection.scalar(text(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'listings'"
        ))
        if table_sql is None:
            print("No listings table found; nothing to migrate.")
            return

        normalized_sql = table_sql.casefold()
        if "markup_percent between 0 and 10" in normalized_sql and "paid_unit_paise * 110" in normalized_sql:
            print("Listing markup checks already allow 10%.")
            return
        if "markup_percent between 0 and 8" not in normalized_sql or "paid_unit_paise * 108" not in normalized_sql:
            raise RuntimeError("The listings table has unexpected markup constraints; no changes were made.")

        inspector = inspect(connection)
        current_columns = {column["name"] for column in inspector.get_columns("listings")}
        expected_columns = {column.name for column in Listing.__table__.columns}
        if current_columns != expected_columns:
            raise RuntimeError("The listings table columns do not match this application version.")
        if TEMP_TABLE in inspector.get_table_names():
            raise RuntimeError(f"Found an existing {TEMP_TABLE} table; inspect the database before retrying.")

        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()
        try:
            replacement = Listing.__table__.to_metadata(Base.metadata, name=TEMP_TABLE)
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                connection.execute(CreateTable(replacement))
                quoted_columns = ", ".join(
                    connection.dialect.identifier_preparer.quote(column.name)
                    for column in Listing.__table__.columns
                )
                connection.exec_driver_sql(
                    f"INSERT INTO {TEMP_TABLE} ({quoted_columns}) "
                    f"SELECT {quoted_columns} FROM listings"
                )
                connection.exec_driver_sql("DROP TABLE listings")
                connection.exec_driver_sql(f"ALTER TABLE {TEMP_TABLE} RENAME TO listings")
                for index in Listing.__table__.indexes:
                    connection.execute(CreateIndex(index))
                foreign_key_errors = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
                if foreign_key_errors:
                    raise RuntimeError("SQLite foreign key validation failed; the migration was rolled back.")
                connection.commit()
            finally:
                if connection.in_transaction():
                    connection.rollback()
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()

    print("Updated SQLite listing markup checks to 10%.")


if __name__ == "__main__":
    migrate()
