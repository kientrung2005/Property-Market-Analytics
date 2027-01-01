import logging
from datetime import date
from decimal import Decimal

import ijson
import psycopg2
from botocore.exceptions import BotoCoreError, ClientError
from psycopg2 import sql
from psycopg2.extras import execute_values

from configs.settings import Settings
from src.database.create_tables import RAW_FIELDS, RAW_TABLE
from src.database.postgresql_connect import PostgresConnect
from src.storage.s3_client import S3Client


SOURCES = ("nhatot", "muaban", "bds123")


def validate_crawl_metadata(metadata: dict[str, str]) -> None:
    status = metadata.get("crawl-status")
    if status is None:
        return  # Files created before crawl metadata was introduced remain readable.
    requested = set(metadata.get("crawl-requested", "").split(","))
    completed = set(filter(None, metadata.get("crawl-completed", "").split(",")))
    if (status not in ("completed", "limited", "incomplete")
        or not requested <= {"sale", "rent"} or not completed <= requested):
        raise ValueError("Invalid crawl metadata on the S3 object.")
    if (status == "incomplete") != (completed != requested):
        raise ValueError("Crawl status does not match the completed transaction groups.")


def raw_text(value: object) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    raise ValueError("Expected a scalar value in a raw listing column.")


class ListingLoader:
    def __init__(self, settings: Settings, storage: S3Client, batch_size: int = 1000) -> None:
        if batch_size < 1:
            raise ValueError("Batch size must be positive.")
        self.settings = settings
        self.storage = storage
        self.batch_size = batch_size
        self.table = sql.Identifier(settings.postgres_raw_schema, RAW_TABLE)
        self.columns = (*RAW_FIELDS, "source_file", "source_record_index")
        self.has_crawl_warnings = False

    def load_file(self, key: str, *, reload: bool = False, metadata: dict[str, str] | None = None) -> int | None:
        metadata = self.storage.file_metadata(key) if metadata is None else metadata
        validate_crawl_metadata(metadata)
        uri = f"s3://{self.storage.bucket}/{key}"
        if metadata.get("crawl-status") == "incomplete":
            requested = set(metadata["crawl-requested"].split(","))
            completed = set(filter(None, metadata.get("crawl-completed", "").split(",")))
            logging.warning(
                "Incomplete crawl %s: completed groups=%s; incomplete groups=%s. Continuing with available data.",
                uri, ",".join(sorted(completed)) or "none", ",".join(sorted(requested - completed)),
            )
        if metadata.get("crawl-skipped"):
            logging.warning("Unreadable listing entries recorded in %s: %s.", uri, metadata["crawl-skipped"])
        if metadata.get("crawl-skipped-pages"):
            logging.warning("Skipped listing pages recorded in %s: %s.", uri, metadata["crawl-skipped-pages"])
        with PostgresConnect(self.settings) as db:
            db.cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (uri,))
            if not reload:
                db.cursor.execute(sql.SQL("SELECT 1 FROM {} WHERE source_file = %s LIMIT 1").format(self.table), (uri,))
                if db.cursor.fetchone() is not None:
                    logging.info("Skipping loaded file %s.", uri)
                    return None
            db.cursor.execute(sql.SQL("DELETE FROM {} WHERE source_file = %s").format(self.table), (uri,))
            statement = sql.SQL("INSERT INTO {} ({}) VALUES %s").format(
                self.table, sql.SQL(", ").join(map(sql.Identifier, self.columns)),
            ).as_string(db.connection)
            count = 0
            batch = []
            with self.storage.open_file(key) as stream:
                events = ijson.parse(stream)
                if next(events, None) != ("", "start_array", None):
                    raise ValueError(f"Expected a JSON array in {uri}.")
                for index, record in enumerate(ijson.items(events, "item")):
                    if not isinstance(record, dict):
                        raise ValueError(f"Expected a JSON object at index {index} in {uri}.")
                    if unexpected := record.keys() - set(RAW_FIELDS):
                        raise ValueError(f"Unexpected fields at index {index} in {uri}: {', '.join(sorted(unexpected))}.")
                    try:
                        row = tuple(raw_text(record.get(field)) for field in RAW_FIELDS)
                    except ValueError as error:
                        raise ValueError(f"Invalid structure at index {index} in {uri}: {error}") from error
                    batch.append((*row, uri, index))
                    if len(batch) == self.batch_size:
                        execute_values(db.cursor, statement, batch, page_size=self.batch_size)
                        count += len(batch)
                        batch.clear()
                if batch:
                    execute_values(db.cursor, statement, batch, page_size=self.batch_size)
                    count += len(batch)
        logging.info("Loaded %s records from %s.", f"{count:,}", uri)
        return count

    def run(self, sources: tuple[str, ...] = SOURCES, *, crawl_date: date | None = None, reload: bool = False) -> int:
        self.has_crawl_warnings = False
        loaded_files = skipped_files = incomplete_files = loaded_rows = found = 0
        files_with_skips = 0
        failed = []
        missing_prefixes = []
        for source in sources:
            prefix = f"raw/{source}/" + (f"date={crawl_date.isoformat()}/" if crawl_date else "")
            source_files = 0
            for key in self.storage.list_json_files(prefix):
                found += 1
                logging.info("Loading %s.", key)
                try:
                    metadata = self.storage.file_metadata(key)
                    count = self.load_file(key, reload=reload, metadata=metadata)
                except (BotoCoreError, ClientError, psycopg2.Error, ijson.JSONError, ValueError, OSError) as error:
                    failed.append(key)
                    logging.error("File was not committed: %s: %s", key, error)
                    continue
                source_files += 1
                if metadata.get("crawl-status") == "incomplete":
                    incomplete_files += 1
                if metadata.get("crawl-skipped") or metadata.get("crawl-skipped-pages"):
                    files_with_skips += 1
                if count is None:
                    skipped_files += 1
                else:
                    loaded_files += 1
                    loaded_rows += count
            if source_files == 0:
                missing_prefixes.append(prefix)
                logging.warning("No usable crawl files available under %s.", prefix)
        if not found:
            raise ValueError("No source JSON files found. Check S3_BUCKET and source/date filters.")
        self.has_crawl_warnings = bool(incomplete_files or files_with_skips or missing_prefixes)
        logging.info("Load summary: %s files loaded, %s already loaded, %s incomplete crawls used, %s files with skipped entries/pages, %s failed, %s missing source prefixes, %s rows loaded.",
                     loaded_files, skipped_files, incomplete_files, files_with_skips, len(failed), len(missing_prefixes), f"{loaded_rows:,}")
        if failed:
            raise ValueError(f"{len(failed)} file(s) failed to load. Fix the errors and rerun; successful files will be skipped.")
        if not (loaded_files or skipped_files):
            raise ValueError("No usable source JSON files were loaded or already available.")
        if incomplete_files or missing_prefixes:
            logging.warning(
                "Continuing ELT with incomplete crawl coverage. Use available records, but do not treat "
                "missing groups as zero listings or compare this run as a complete market snapshot."
            )
        elif files_with_skips:
            logging.warning("Continuing ELT with completed crawls that skipped unreadable entries or listing pages. Review the warnings above.")
        return loaded_rows
