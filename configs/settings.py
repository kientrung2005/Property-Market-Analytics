import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    s3_bucket: str | None
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_user: str = "property_user"
    postgres_password: str | None = field(default=None, repr=False)
    postgres_db: str = "property_market_dw"
    postgres_raw_schema: str = "raw"
    postgres_schema: str = "property_analytics"


def load_settings() -> Settings:
    load_dotenv(PROJECT_ROOT / ".env", encoding="utf-8-sig")
    return Settings(
        s3_bucket=os.getenv("S3_BUCKET"),
        postgres_host=os.getenv("POSTGRES_HOST", "localhost"),
        postgres_port=int(os.getenv("POSTGRES_PORT", "5432")),
        postgres_user=os.getenv("POSTGRES_USER", "property_user"),
        postgres_password=os.getenv("POSTGRES_PASSWORD"),
        postgres_db=os.getenv("POSTGRES_DB", "property_market_dw"),
        postgres_raw_schema=os.getenv("POSTGRES_RAW_SCHEMA", "raw"),
        postgres_schema=os.getenv("POSTGRES_SCHEMA", "property_analytics"),
    )
