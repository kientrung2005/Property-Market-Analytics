import sys
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from src.crawlers.raw_listing import CrawlTransaction, RawListing, Transaction
from src.storage.s3_client import S3UploadError, upload_json
from src.utils.listing_utils import serialize_listings, vietnam_date, write_json


class BaseCrawler(ABC):
    source: str
    name: str

    def __init__(self, transaction: CrawlTransaction) -> None:
        self.transactions: tuple[Transaction, ...] = ("sale", "rent") if transaction == "both" else (transaction,)

    @abstractmethod
    def crawl(self, now: datetime, run_id: str) -> list[RawListing]:
        pass

    def run(
        self, *, bucket: str | None = None, output: Path | None = None, print_json: bool = False,
    ) -> list[RawListing]:
        now = datetime.now(UTC)
        run_id = uuid4().hex
        records = self.crawl(now, run_id)
        content = serialize_listings(records)

        if output is not None:
            write_json(content, output)
            print(f"Wrote {len(records)} {self.name} listings to {output}.", file=sys.stderr)
        if bucket and records:
            key = f"raw/{self.source}/date={vietnam_date(now)}/{run_id}.json"
            print(f"Uploading {len(records)} {self.name} listings to S3.", file=sys.stderr, flush=True)
            try:
                uri = upload_json(bucket, key, content)
            except S3UploadError as error:
                raise S3UploadError(f"S3 upload to s3://{bucket}/{key} failed: {error}") from error
            print(f"Uploaded {len(records)} {self.name} listings to {uri}.", file=sys.stderr)
        if print_json:
            sys.stdout.buffer.write(content)

        return records
