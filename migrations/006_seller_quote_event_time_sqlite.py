"""Add the optional seller-supplied event time to existing SQLite quotes."""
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
        raise RuntimeError("Use 006_seller_quote_event_time.sql for PostgreSQL.")
    if engine.url.database in (None, ":memory:"):
        raise RuntimeError("Set DATABASE_URL to an existing SQLite database file.")

    database_path = Path(engine.url.database)
    if not database_path.is_absolute():
        database_path = ROOT / database_path
    if not database_path.is_file():
        raise RuntimeError(f"SQLite database does not exist: {database_path}")

    with engine.begin() as connection:
        tables = set(inspect(connection).get_table_names())
        if "seller_quotes" not in tables:
            print("No seller_quotes table found; nothing to migrate.")
            return
        columns = {
            column["name"]
            for column in inspect(connection).get_columns("seller_quotes")
        }
        if "event_time" in columns:
            print("Seller quote event time is already migrated.")
            return
        connection.execute(text("ALTER TABLE seller_quotes ADD COLUMN event_time TIME"))

    print("Added seller_quotes.event_time.")


if __name__ == "__main__":
    migrate()
