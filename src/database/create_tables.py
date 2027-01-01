import logging
import sys
from pathlib import Path

from psycopg2 import sql

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from configs.settings import Settings, load_settings
from src.crawlers.raw_listing import RawListing
from src.database.postgresql_connect import PostgresConnect


RAW_FIELDS = tuple(RawListing.__annotations__)
RAW_TABLE = "raw_listings"


def create_tables(settings: Settings) -> None:
    schema = settings.postgres_raw_schema
    table = sql.Identifier(schema, RAW_TABLE)
    columns = sql.SQL(", ").join(sql.SQL("{} TEXT").format(sql.Identifier(name)) for name in RAW_FIELDS)
    with PostgresConnect(settings) as db:
        db.cursor.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        db.cursor.execute(sql.SQL("""
            CREATE TABLE IF NOT EXISTS {} (
                {},
                source_file TEXT NOT NULL,
                source_record_index BIGINT NOT NULL CHECK (source_record_index >= 0),
                loaded_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (source_file, source_record_index)
            )
        """).format(table, columns))
        db.cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s",
            (schema, RAW_TABLE),
        )
        existing = {row[0] for row in db.cursor.fetchall()}
        if "address_system" not in existing:
            db.cursor.execute(sql.SQL("ALTER TABLE {} ADD COLUMN address_system TEXT").format(table))
            existing.add("address_system")
        required = set(RAW_FIELDS) | {"source_file", "source_record_index", "loaded_at"}
        if missing := required - existing:
            raise ValueError(f"{schema}.{RAW_TABLE} is missing columns: {', '.join(sorted(missing))}. No data was changed.")
        db.cursor.execute(sql.SQL("""
            CREATE INDEX IF NOT EXISTS raw_listings_listing_idx
            ON {} (source, source_listing_id, crawl_run_id)
        """).format(table))
    logging.info("Raw table %s.%s is ready.", schema, RAW_TABLE)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    create_tables(load_settings())
