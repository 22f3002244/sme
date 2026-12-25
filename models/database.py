
import json
import os
from pathlib import Path

import boto3
from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker

from .models import Base


def get_database_url():
    secret_id = os.getenv("DB_SECRET_ID")

    if not secret_id:
        return os.getenv(
            "DATABASE_URL",
            "sqlite:///instance/sortmyentries.db",
        )

    region = (
        os.getenv("AWS_REGION")
        or os.getenv("AWS_DEFAULT_REGION")
        or "ap-south-1"
    )

    client = boto3.client("secretsmanager", region_name=region)
    response = client.get_secret_value(SecretId=secret_id)
    credentials = json.loads(response["SecretString"])

    certificate_path = (
        Path(__file__).resolve().parents[1] / "global-bundle.pem"
    )

    if not certificate_path.is_file():
        raise FileNotFoundError(
            f"RDS certificate bundle not found: {certificate_path}"
        )

    return URL.create(
        drivername="postgresql+psycopg",
        username=credentials["username"],
        password=credentials["password"],
        host=credentials["host"],
        port=int(credentials.get("port", 5432)),
        database=credentials["dbname"],
        query={
            "sslmode": "verify-full",
            "sslrootcert": str(certificate_path),
        },
    )


database_url = get_database_url()

if isinstance(database_url, str) and database_url.startswith("sqlite:///"):
    if database_url != "sqlite:///:memory:":
        Path(database_url.removeprefix("sqlite:///")).parent.mkdir(
            parents=True,
            exist_ok=True,
        )

engine_options = {"pool_pre_ping": True}

if os.getenv("AWS_LAMBDA_FUNCTION_NAME"):
    engine_options.update(
        pool_size=1,
        max_overflow=0,
        pool_recycle=300,
    )

engine = create_engine(database_url, **engine_options)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def init_db() -> None:
    """For development. Use Alembic migrations in production."""
    Base.metadata.create_all(engine)


if __name__ == "__main__":
    init_db()
    print("Tables created.")
