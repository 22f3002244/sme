import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from .models import Base

database_url = os.getenv("DATABASE_URL", "sqlite:///instance/sortmyentries.db")
if database_url.startswith("sqlite:///") and database_url != "sqlite:///:memory:":
    Path(database_url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)

engine_options = {"pool_pre_ping": True}
if os.getenv("AWS_LAMBDA_FUNCTION_NAME"):
    engine_options.update(pool_size=1, max_overflow=0, pool_recycle=300)
engine = create_engine(database_url, **engine_options)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def init_db() -> None:
    """For development. Use Alembic migrations in production."""
    Base.metadata.create_all(engine)


if __name__ == "__main__":
    init_db()
    print("Tables created.")
