import json
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from dataclasses import dataclass
from itertools import islice
from http.client import IncompleteRead
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from typing import TypeVar
from urllib.error import HTTPError, URLError
from uuid import uuid4

from src.crawlers.raw_listing import CrawlTransaction, Listing, Transaction
from src.storage.s3_client import S3UploadError, upload_json, validate_s3_upload
from src.utils.listing_utils import REQUEST_RETRIES, serialize_listings, vietnam_date, write_json

Item = TypeVar("Item")
Result = TypeVar("Result")


class PartialCrawlError(ValueError):
    def __init__(self, cause: OSError | ValueError, records: list[Listing]) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.records = records


@dataclass
class CrawlCheck:
    attempts: int = 0
    pages: int = 0
    empty_result: bool = False
    pagination_finished: bool = False
    collected: int = 0
    skipped: int = 0
    skipped_pages: int = 0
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
            if check.error:
                check.status = "incomplete"
            elif check.collected == 0 and (check.skipped or check.skipped_pages or not (check.empty_result and check.pagination_finished)):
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
                f"collected={check.collected}, skipped={check.skipped}, skipped_pages={check.skipped_pages}.",
                file=sys.stderr, flush=True,
            )
        return complete

    def load_listing_page(self, fetch: Callable[[], Result], url: str, *, skip_unavailable: bool = False) -> Result | None:
        for attempt in range(REQUEST_RETRIES + 1):
            self.check_cancelled()
            try:
                return fetch()
            except HTTPError as error:
                if error.code not in (404, 410, 408, 500, 502, 503, 504):
                    raise
                retry = error.code in (404, 410) and attempt < REQUEST_RETRIES
                if not retry and not skip_unavailable:
                    raise
                message = str(error)
                error.close()
                if retry:
                    print(f"Retrying {self.name} page at {url}, attempt {attempt + 2}/3: {message}.", file=sys.stderr, flush=True)
                    continue
            except json.JSONDecodeError as error:
                if attempt < REQUEST_RETRIES:
                    print(f"Retrying invalid {self.name} page JSON at {url}, attempt {attempt + 2}/3.", file=sys.stderr, flush=True)
                    continue
                if not skip_unavailable:
                    raise
                message = str(error)
            except (URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
                if not skip_unavailable:
                    raise
                message = str(error)
            print(f"WARNING: {self.name} page unavailable after retries at {url}: {message}.", file=sys.stderr, flush=True)
            return None
        raise RuntimeError("Listing page retries exhausted.")

    def iter_listing_records(
        self, transaction: Transaction, entries: Iterable[tuple[str, Item]],
        build: Callable[[str, Item], Listing], reload: Callable[[str, int], Item | None], *, page_url: str,
    ) -> Iterator[Listing]:
        failures: list[tuple[str, str]] = []
        data_errors = (ValueError, TypeError, KeyError, AttributeError, OverflowError)

        def read(reference: str, entry: Item | None) -> Listing:
            if entry is None:
                raise ValueError("Listing not found on the reloaded page.")
            record = build(reference, entry)
            if record["source"] != self.source or record["transaction_type"] != transaction or not record["source_listing_id"]:
                raise ValueError("Unexpected listing identity, source or transaction.")
            serialize_listings([record])
            return record

        for reference, entry in entries:
            self.check_cancelled()
            try:
                record = read(reference, entry)
            except data_errors as error:
                failures.append((reference, str(error)))
            else:
                yield record
        for reference, message in failures:
            for attempt in range(2, REQUEST_RETRIES + 2):
                self.check_cancelled()
                print(
                    f"Retrying {self.name} listing {reference} at {page_url}, attempt {attempt}/3: {message}.",
                    file=sys.stderr, flush=True,
                )
                entry = reload(reference, attempt)
                try:
                    record = read(reference, entry)
                except data_errors as error:
                    message = str(error)
                else:
                    yield record
                    break
            else:
                self.checks[transaction].skipped += 1
                print(
                    f"WARNING: Skipping {self.name} listing {reference} at {page_url} after 3 attempts: {message}.",
                    file=sys.stderr, flush=True,
                )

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
                best_records: list[Listing] = []
                best_check: CrawlCheck | None = None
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
                        if isinstance(error, PartialCrawlError):
                            current = error.records
                            error = error.cause
                        else:
                            current = []
                        check.status = "incomplete"
                        check.error = str(error)
                        blocked = isinstance(error, HTTPError) and error.code in (403, 429)
                        if isinstance(error, HTTPError):
                            error.close()
                        self.check_records(current)
                    missing = check.status == "incomplete"
                    if not missing:
                        if check.skipped or check.skipped_pages:
                            print(
                                f"WARNING: {self.name} {transaction} finished with {check.skipped} unreadable entries "
                                f"and {check.skipped_pages} listing pages skipped after retries. Keeping {len(current)} listings.",
                                file=sys.stderr, flush=True,
                            )
                        records.extend(current)
                        break
                    if best_check is None or (check.pagination_finished, check.collected) > (best_check.pagination_finished, best_check.collected):
                        best_records = current
                        best_check = check
                    print(f"{self.name} {transaction} check failed: {check.error or check.status}.", file=sys.stderr, flush=True)
                    if attempt == 3 or blocked:
                        check.status = "incomplete"
                        check.error = check.error or "Transaction did not finish successfully after retries."
                        break
                    print(f"Retrying {self.name} {transaction} in 5 seconds.", file=sys.stderr, flush=True)
                    self._cancelled.wait(5)
                if self.checks[transaction].status == "incomplete" and best_check is not None:
                    best_check.attempts = attempt
                    self.checks[transaction] = best_check
                    records.extend(best_records)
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
        completed_transactions = [transaction for transaction, check in self.checks.items() if check.status in finished_statuses]
        has_data = bool(records) or bool(completed_transactions)
        content = serialize_listings(records) if has_data else b""

        if output is not None and has_data:
            write_json(content, output)
            print(f"Wrote {len(records)} {self.name} listings to {output}.", file=sys.stderr)
        if bucket and has_data:
            self.check_cancelled()
            filename = f"list-only-{run_id}.json"
            key = f"raw/{self.source}/date={vietnam_date(now)}/{filename}"
            print(f"Uploading {len(records)} {self.name} listings to S3.", file=sys.stderr, flush=True)
            try:
                status = "incomplete" if not complete else (
                    "limited" if any(check.status == "limited" for check in self.checks.values()) else "completed"
                )
                metadata = {
                    "crawl-status": status,
                    "crawl-requested": ",".join(self.transactions),
                    "crawl-completed": ",".join(completed_transactions),
                    "crawl-run-id": run_id,
                }
                skipped = ",".join(f"{transaction}={check.skipped}" for transaction, check in self.checks.items() if check.skipped)
                if skipped:
                    metadata["crawl-skipped"] = skipped
                skipped_pages = ",".join(f"{transaction}={check.skipped_pages}" for transaction, check in self.checks.items() if check.skipped_pages)
                if skipped_pages:
                    metadata["crawl-skipped-pages"] = skipped_pages
                uri = upload_json(bucket, key, content, metadata=metadata)
            except S3UploadError as error:
                raise S3UploadError(f"S3 upload to s3://{bucket}/{key} failed: {error}") from error
            print(f"Uploaded {len(records)} {self.name} listings to {uri}.", file=sys.stderr)
        if print_json and complete:
            sys.stdout.buffer.write(content)

        if not complete:
            raise ValueError(f"{self.name} group check failed. Review crawl errors and pagination.")
        return records
