"""Replace the cricket ask category with sport in an existing SQLite database."""
import sys
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import inspect, text
from sqlalchemy.schema import CreateIndex, CreateTable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from models.database import engine
from models.models import Base, BuyerAsk


TEMP_TABLE = "buyer_asks_sport_upgrade"


def migrate():
    if engine.dialect.name != "sqlite":
        raise RuntimeError("Use 005_sport_category.sql for PostgreSQL.")
    if engine.url.database in (None, ":memory:"):
        raise RuntimeError("Set DATABASE_URL to an existing SQLite database file.")

    database_path = Path(engine.url.database)
    if not database_path.is_absolute():
        database_path = ROOT / database_path
    if not database_path.is_file():
        raise RuntimeError(f"SQLite database does not exist: {database_path}")

    with engine.connect() as connection:
        tables = set(inspect(connection).get_table_names())
        if "buyer_asks" not in tables:
            print("No buyer_asks table found; nothing to migrate.")
            return

        table_sql = connection.scalar(text(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'buyer_asks'"
        ))
        normalized_sql = (table_sql or "").casefold()
        if "'sport'" in normalized_sql and "'cricket'" not in normalized_sql:
            print("Sport category is already migrated.")
            return

        columns = {column["name"] for column in inspect(connection).get_columns("buyer_asks")}
        expected_columns = {column.name for column in BuyerAsk.__table__.columns}
        if columns != expected_columns:
            raise RuntimeError("The buyer_asks table columns do not match this application version.")
        if TEMP_TABLE in tables:
            raise RuntimeError(f"Found an existing {TEMP_TABLE} table; inspect before retrying.")

        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                replacement = BuyerAsk.__table__.to_metadata(
                    Base.metadata, name=TEMP_TABLE
                )
                connection.execute(CreateTable(replacement))
                quoted_columns = []
                selected_columns = []
                for column in BuyerAsk.__table__.columns:
                    name = connection.dialect.identifier_preparer.quote(column.name)
                    quoted_columns.append(name)
                    selected_columns.append(
                        "CASE WHEN category = 'cricket' THEN 'sport' ELSE category END"
                        if column.name == "category" else name
                    )
                connection.exec_driver_sql(
                    f"INSERT INTO {TEMP_TABLE} ({', '.join(quoted_columns)}) "
                    f"SELECT {', '.join(selected_columns)} FROM buyer_asks"
                )
                connection.exec_driver_sql("DROP TABLE buyer_asks")
                connection.exec_driver_sql(
                    f"ALTER TABLE {TEMP_TABLE} RENAME TO buyer_asks"
                )
                for index in BuyerAsk.__table__.indexes:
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

    print("Migrated buyer ask categories from cricket to sport.")


if __name__ == "__main__":
    migrate()
