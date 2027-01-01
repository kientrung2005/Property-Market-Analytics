import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from typing import TypeVar
from urllib.error import HTTPError
from uuid import uuid4

from src.crawlers.raw_listing import CrawlTransaction, Listing, Transaction
from src.storage.s3_client import S3UploadError, upload_json, validate_s3_upload
from src.utils.listing_utils import serialize_listings, vietnam_date, write_json

Item = TypeVar("Item")
Result = TypeVar("Result")


@dataclass
class CrawlCheck:
    attempts: int = 0
    pages: int = 0
    empty_result: bool = False
    pagination_finished: bool = False
    collected: int = 0
    status: str = "pending"
    error: str | None = None


class BaseCrawler(ABC):
    source: str
    name: str

    def __init__(self, transaction: CrawlTransaction, workers: int = 1) -> None:
        if workers < 1:
            raise ValueError("Workers must be positive.")
        self.transactions: tuple[Transaction, ...] = ("sale", "rent") if transaction == "both" else (transaction,)
        self.workers = workers
        self._cancelled = Event()
        self._worker_failed = Event()
        self._request_lock = Lock()
        self._last_request: float | None = None
        self.checks = {transaction: CrawlCheck() for transaction in self.transactions}

    def record_page(self, transaction: Transaction, *, empty: bool = False) -> None:
        check = self.checks[transaction]
        check.pages += 1
        check.empty_result = check.empty_result or empty

    def check_records(self, records: list[Listing]) -> bool:
        counts = {transaction: set() for transaction in self.transactions}
        for record in records:
            if record["source"] != self.source or record["transaction_type"] not in counts:
                raise ValueError("Unexpected source or transaction in crawl output.")
            counts[record["transaction_type"]].add(record["source_listing_id"])
        complete = True
        for transaction in self.transactions:
            check = self.checks[transaction]
            check.collected = len(counts[transaction])
            limited = (
                getattr(self, "pages", None) is not None or getattr(self, "limit", None) is not None
                or getattr(self, "start_page", 1) != 1
            )
            if check.collected == 0 and not (check.empty_result and check.pagination_finished):
                check.status = "incomplete"
            elif limited:
                check.status = "limited"
            elif not check.pagination_finished:
                check.status = "incomplete"
            else:
                check.status = "completed"
            complete = complete and check.status != "incomplete"
            print(
                f"Check {self.name} {transaction}: {check.status}, pages={check.pages}, "
                f"collected={check.collected}.",
                file=sys.stderr, flush=True,
            )
        return complete

    def cancel(self) -> None:
        self._cancelled.set()

    def check_cancelled(self) -> None:
        if self._cancelled.is_set() or self._worker_failed.is_set():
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
        with ThreadPoolExecutor(max_workers=self.workers) as executor:
            jobs = {}
            while limit is None or collected < limit:
                self.check_cancelled()
                slots = self.workers if limit is None else min(self.workers, limit - collected)
                available = slots - len(jobs) - len(ready)
                for item in islice(pending, max(0, available)):
                    jobs[executor.submit(fetch, item)] = submitted
                    submitted += 1
                if not jobs:
                    return
                done, _ = wait(jobs, return_when=FIRST_COMPLETED)
                for job in done:
                    if (error := job.exception()) is not None:
                        self._worker_failed.set()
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
        if self.workers > 1 and len(self.transactions) > 1:
            yield from self.iter_parallel(self.transactions, crawl)
        else:
            for transaction in self.transactions:
                yield crawl(transaction)

    @abstractmethod
    def crawl(self, now: datetime, run_id: str) -> list[Listing]:
        pass

    def crawl_with_retries(self, now: datetime, run_id: str) -> list[Listing]:
        transactions = self.transactions
        records: list[Listing] = []
        blocked = False
        try:
            for transaction in transactions:
                self.transactions = (transaction,)
                if blocked:
                    self.checks[transaction].status = "incomplete"
                    self.checks[transaction].error = "Source blocked requests during this run."
                    continue
                for attempt in range(1, 4):
                    self._worker_failed.clear()
                    self.check_cancelled()
                    check = CrawlCheck(attempts=attempt)
                    self.checks[transaction] = check
                    current: list[Listing] = []
                    print(f"Crawling {self.name} {transaction}, attempt {attempt}/3.", file=sys.stderr, flush=True)
                    try:
                        current = self.crawl(now, run_id)
                        self.check_cancelled()
                        self.check_records(current)
                    except InterruptedError:
                        raise
                    except (OSError, ValueError) as error:
                        check.status = "incomplete"
                        check.error = str(error)
                        blocked = isinstance(error, HTTPError) and error.code in (403, 429)
                        if isinstance(error, HTTPError):
                            error.close()
                    missing = check.status == "incomplete"
                    if not missing:
                        records.extend(current)
                        break
                    print(f"{self.name} {transaction} check failed: {check.error or check.status}.", file=sys.stderr, flush=True)
                    if attempt == 3 or blocked:
                        check.status = "incomplete"
                        check.error = check.error or "Transaction did not finish successfully after retries."
                        break
                    print(f"Retrying {self.name} {transaction} in 5 seconds.", file=sys.stderr, flush=True)
                    self._cancelled.wait(5)
        finally:
            self.transactions = transactions
            self._worker_failed.clear()
        return records

    def run(
        self, *, bucket: str | None = None, output: Path | None = None, print_json: bool = False,
    ) -> list[Listing]:
        self.check_cancelled()
        if bucket:
            validate_s3_upload()
        self.checks = {transaction: CrawlCheck() for transaction in self.transactions}
        now = datetime.now(UTC)
        run_id = uuid4().hex
        records = self.crawl_with_retries(now, run_id)
        self.check_cancelled()
        finished_statuses = {"completed", "limited"}
        complete = all(check.status in finished_statuses for check in self.checks.values())
        if not complete:
            completed_groups = [transaction for transaction, check in self.checks.items() if check.status in finished_statuses]
            incomplete_groups = [transaction for transaction in self.transactions if transaction not in completed_groups]
            print(
                f"WARNING: {self.name} crawl incomplete. Completed groups: {','.join(completed_groups) or 'none'}. "
                f"Incomplete groups: {','.join(incomplete_groups)}. Available records: {len(records)}.",
                file=sys.stderr, flush=True,
            )
        if not (output or bucket or print_json):
            if not complete:
                raise ValueError(f"{self.name} group check failed. Review crawl errors and pagination.")
            return records
        uploaded_transactions = [transaction for transaction, check in self.checks.items() if check.status in finished_statuses]
        content = serialize_listings(records) if uploaded_transactions else b""

        if output is not None and uploaded_transactions:
            write_json(content, output)
            print(f"Wrote {len(records)} {self.name} listings to {output}.", file=sys.stderr)
        if bucket and uploaded_transactions:
            self.check_cancelled()
            filename = f"list-only-{run_id}.json"
            key = f"raw/{self.source}/date={vietnam_date(now)}/{filename}"
            print(f"Uploading {len(records)} {self.name} listings to S3.", file=sys.stderr, flush=True)
            try:
                status = "incomplete" if not complete else (
                    "limited" if any(check.status == "limited" for check in self.checks.values()) else "completed"
                )
                uri = upload_json(bucket, key, content, metadata={
                    "crawl-status": status,
                    "crawl-requested": ",".join(self.transactions),
                    "crawl-completed": ",".join(uploaded_transactions),
                    "crawl-run-id": run_id,
                })
            except S3UploadError as error:
                raise S3UploadError(f"S3 upload to s3://{bucket}/{key} failed: {error}") from error
            print(f"Uploaded {len(records)} {self.name} listings to {uri}.", file=sys.stderr)
        if print_json and complete:
            sys.stdout.buffer.write(content)

        if not complete:
            raise ValueError(f"{self.name} group check failed. Review crawl errors and pagination.")
        return records
