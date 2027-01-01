import argparse
import logging
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from time import perf_counter

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import psycopg2
from botocore.exceptions import BotoCoreError, ClientError

from configs.settings import PROJECT_ROOT, load_settings
from src.database.create_tables import create_tables
from src.database.load_to_postgres import SOURCES, ListingLoader
from src.storage.s3_client import S3Client


def find_dbt() -> str:
    executable = Path(sys.executable).parent / ("dbt.exe" if os.name == "nt" else "dbt")
    if executable.is_file():
        return str(executable)
    if command := shutil.which("dbt"):
        return command
    raise ValueError("Install the project dependencies first: python -m pip install -r requirements.txt")


def main() -> int:
    parser = argparse.ArgumentParser(description="Load S3 JSON into PostgreSQL raw tables and build dbt models.")
    parser.add_argument("--source", choices=("all", *SOURCES), default="all")
    parser.add_argument("--date", type=date.fromisoformat, help="Only load files from this crawl date (YYYY-MM-DD).")
    parser.add_argument("--batch-size", type=int, default=1000, help="Raw rows buffered per insert (default: 1000).")
    parser.add_argument("--reload", action="store_true", help="Atomically reload files already present in raw.")
    parser.add_argument("--load-only", action="store_true", help="Load raw data without running dbt.")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be positive.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    started = perf_counter()
    try:
        settings = load_settings()
        if not settings.s3_bucket:
            raise ValueError("Set S3_BUCKET in .env.")
        dbt = None if args.load_only else find_dbt()
        create_tables(settings)
        sources = SOURCES if args.source == "all" else (args.source,)
        with S3Client(settings.s3_bucket) as storage:
            loader = ListingLoader(settings, storage, args.batch_size)
            loader.run(sources, crawl_date=args.date, reload=args.reload)
        if dbt:
            logging.info("Building and testing dbt models.")
            environment = os.environ.copy()
            environment.setdefault("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")
            subprocess.run(
                [dbt, "build", "--project-dir", str(PROJECT_ROOT / "dbt"), "--profiles-dir", str(PROJECT_ROOT / "dbt")],
                cwd=PROJECT_ROOT / "dbt", env=environment, check=True,
            )
    except KeyboardInterrupt:
        logging.warning("ELT interrupted. The current uncommitted file is rolled back; committed files can be resumed.")
        return 130
    except (ValueError, psycopg2.Error, BotoCoreError, ClientError, OSError, subprocess.CalledProcessError) as error:
        logging.error("ELT failed: %s", error)
        return 1
    if loader.has_crawl_warnings:
        logging.warning("ELT completed in %.1f seconds with incomplete crawl coverage. Review the warnings above.", perf_counter() - started)
    else:
        logging.info("ELT completed in %.1f seconds.", perf_counter() - started)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
