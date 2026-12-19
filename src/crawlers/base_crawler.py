import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from typing import TypeVar
from uuid import uuid4

from src.crawlers.raw_listing import CrawlTransaction, Listing, Transaction
from src.storage.s3_client import S3UploadError, upload_json
from src.utils.listing_utils import serialize_listings, vietnam_date, write_json

Item = TypeVar("Item")
Result = TypeVar("Result")


class BaseCrawler(ABC):
    source: str
    name: str

    def __init__(self, transaction: CrawlTransaction, detail_workers: int = 1, *, list_only: bool = False) -> None:
        if detail_workers < 1:
            raise ValueError("Detail workers must be positive.")
        self.transactions: tuple[Transaction, ...] = ("sale", "rent") if transaction == "both" else (transaction,)
        self.detail_workers = detail_workers
        self.list_only = list_only
        self._cancelled = Event()
        self._request_lock = Lock()
        self._last_request: float | None = None

    def cancel(self) -> None:
        self._cancelled.set()

    def check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise InterruptedError("Crawl cancelled.")

    def wait_before_request(self, interval: float) -> None:
        with self._request_lock:
            delay = interval
            if self._last_request is not None:
                delay = max(0.0, interval - (monotonic() - self._last_request))
            self._cancelled.wait(delay)
            self.check_cancelled()
            self._last_request = monotonic()

    def iter_parallel(
        self, items: Iterable[Item], fetch: Callable[[Item], Result | None], limit: int | None = None,
    ) -> Iterator[Result]:
        pending = iter(items)
        collected = 0
        submitted = 0
        next_result = 0
        ready: dict[int, Result | None] = {}
        with ThreadPoolExecutor(max_workers=self.detail_workers) as executor:
            jobs = {}
            while limit is None or collected < limit:
                self.check_cancelled()
                slots = self.detail_workers if limit is None else min(self.detail_workers, limit - collected)
                available = slots - len(jobs) - len(ready)
                for item in islice(pending, max(0, available)):
                    jobs[executor.submit(fetch, item)] = submitted
                    submitted += 1
                if not jobs:
                    return
                done, _ = wait(jobs, return_when=FIRST_COMPLETED)
                for job in done:
                    if (error := job.exception()) is not None:
                        self.cancel()
                        for remaining in jobs:
                            remaining.cancel()
                        raise error
                for job in done:
                    ready[jobs.pop(job)] = job.result()
                while next_result in ready:
                    result = ready.pop(next_result)
                    next_result += 1
                    if result is not None:
                        collected += 1
                        yield result

    def iter_transactions(self, crawl: Callable[[Transaction], Result]) -> Iterator[Result]:
        if self.list_only and self.detail_workers > 1 and len(self.transactions) > 1:
            yield from self.iter_parallel(self.transactions, crawl)
        else:
            for transaction in self.transactions:
                yield crawl(transaction)

    @abstractmethod
    def crawl(self, now: datetime, run_id: str) -> list[Listing]:
        pass

    def run(
        self, *, bucket: str | None = None, output: Path | None = None, print_json: bool = False,
    ) -> list[Listing]:
        self.check_cancelled()
        now = datetime.now(UTC)
        run_id = uuid4().hex
        records = self.crawl(now, run_id)
        self.check_cancelled()
        if not (output or bucket or print_json):
            return records
        content = serialize_listings(records, list_only=self.list_only)

        if output is not None:
            write_json(content, output)
            print(f"Wrote {len(records)} {self.name} listings to {output}.", file=sys.stderr)
        if bucket and records:
            self.check_cancelled()
            filename = f"list-only-{run_id}.json" if self.list_only else f"{run_id}.json"
            key = f"raw/{self.source}/date={vietnam_date(now)}/{filename}"
            print(f"Uploading {len(records)} {self.name} listings to S3.", file=sys.stderr, flush=True)
            try:
                uri = upload_json(bucket, key, content)
            except S3UploadError as error:
                raise S3UploadError(f"S3 upload to s3://{bucket}/{key} failed: {error}") from error
            print(f"Uploaded {len(records)} {self.name} listings to {uri}.", file=sys.stderr)
        if print_json:
            sys.stdout.buffer.write(content)

        return records
