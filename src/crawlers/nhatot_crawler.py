import argparse
import json
import sys
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from configs.settings import load_settings
from src.crawlers.base_crawler import BaseCrawler, PartialCrawlError
from src.crawlers.raw_listing import CrawlTransaction, Listing, RawListing, Transaction
from src.storage.s3_client import S3UploadError
from src.utils.listing_utils import REQUEST_RETRIES, USER_AGENT, VIETNAM_TIMEZONE, fetch_with_retry, total_listing_price, vietnam_date
from src.utils.location_utils import normalize_province


LISTINGS_URL = "https://gateway.chotot.com/v1/public/ad-listing"
REAL_ESTATE_CATEGORY = 1000
REPORTED_TOTAL_LIMIT = 10_000
SEARCH_WINDOW = 20_000
PROPERTY_TYPES = {
    "1010": "apartment",
    "1020": "house",
    "1030": "commercial",
    "1040": "land",
    "1050": "room",
}
TRANSACTION_CODES: dict[Transaction, str] = {"sale": "s", "rent": "u"}
CATEGORY_IDS: dict[Transaction, tuple[int, ...]] = {
    "sale": (1010, 1020, 1030, 1040),
    "rent": (1010, 1020, 1030, 1040, 1050),
}
PriceRange = tuple[int, int | None]


def fetch_json(
    url: str, *, wait: Callable[[float], None] = time.sleep, interval: float = 1,
) -> object:
    request = Request(url, headers={
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    })
    def read() -> object:
        with urlopen(request, timeout=15) as response:
            return json.load(response)

    return fetch_with_retry(read, url, wait=wait, interval=interval)


def fetch_listings(
    page_size: int, offset: int, transaction: Transaction, *, category: int = REAL_ESTATE_CATEGORY,
    price_range: PriceRange | None = None,
    wait: Callable[[float], None] = time.sleep,
) -> tuple[list[dict], int | None]:
    filters = {
        "cg": category,
        "st": TRANSACTION_CODES[transaction],
        "limit": page_size,
        "o": offset,
    }
    if price_range is not None:
        low, high = price_range
        filters["price"] = f"{low}-{high if high is not None else ''}"
    payload = fetch_json(f"{LISTINGS_URL}?{urlencode(filters)}", wait=wait)
    if not isinstance(payload, dict) or not isinstance(payload.get("ads"), list):
        raise ValueError(f"Expected a Nha Tot ads list at offset {offset}.")
    total = payload.get("total")
    if total is not None and (type(total) is not int or total < 0):
        raise ValueError(f"Nha Tot returned an invalid total at offset {offset}.")
    if total == 0 and payload["ads"]:
        raise ValueError(f"Nha Tot returned listings with a zero total at offset {offset}.")
    return payload["ads"], total


def fetch_batch(
    page_size: int, offset: int, transaction: Transaction, *, category: int = REAL_ESTATE_CATEGORY,
    price_range: PriceRange | None = None, wait: Callable[[float], None] = time.sleep,
) -> tuple[list[dict], int | None, int]:
    for attempt in range(REQUEST_RETRIES + 1 if page_size == 1 else 1):
        try:
            ads, total = fetch_listings(page_size, offset, transaction, category=category, price_range=price_range, wait=wait)
            return ads, total, 0
        except HTTPError as error:
            if error.code != 404:
                raise
            try:
                payload = json.loads(error.read(16_384))
                message = payload.get("message", "") if isinstance(payload, dict) else ""
            except (ValueError, OSError):
                message = ""
            error.close()
            prefix = f"entity not found - param value label not found, key: {TRANSACTION_CODES[transaction]}."
            if not isinstance(message, str) or not message.startswith(prefix):
                raise
            label_category = message[len(prefix):].partition(".")[0]
            if label_category not in PROPERTY_TYPES or (category != REAL_ESTATE_CATEGORY and label_category != str(category)):
                raise
            if page_size == 1:
                if attempt < REQUEST_RETRIES:
                    print(
                        f"Retrying unreadable Nha Tot {transaction} entry at category {category}, "
                        f"price {price_range}, offset {offset}, attempt {attempt + 2}/3.",
                        file=sys.stderr, flush=True,
                    )
                    continue
                print(
                    f"WARNING: Skipping unreadable Nha Tot {transaction} entry at category {category}, "
                    f"price {price_range}, offset {offset} after {attempt + 1} loads: {message}.",
                    file=sys.stderr, flush=True,
                )
                return [], None, 1
            print(
                f"Splitting failed Nha Tot {transaction} batch at category {category}, "
                f"price {price_range}, offset {offset}, size {page_size}: {message}.",
                file=sys.stderr, flush=True,
            )
    left_size = page_size // 2
    left, left_total, left_skipped = fetch_batch(
        left_size, offset, transaction, category=category, price_range=price_range, wait=wait,
    )
    right, right_total, right_skipped = fetch_batch(
        page_size - left_size, offset + left_size, transaction, category=category, price_range=price_range, wait=wait,
    )
    return left + right, right_total if right_total is not None else left_total, left_skipped + right_skipped


def validate_ads(ads: list[dict], transaction: Transaction, category: int, price_range: PriceRange | None) -> None:
    for ad in ads:
        if not isinstance(ad, dict) or not ad.get("list_id"):
            raise ValueError("Nha Tot returned a listing without list_id.")
        if ad.get("type") not in (None, TRANSACTION_CODES[transaction]):
            raise ValueError("Nha Tot returned an unexpected transaction type.")
        if category != REAL_ESTATE_CATEGORY and str(ad.get("category")) != str(category):
            raise ValueError(f"Nha Tot returned a listing outside category {category}.")
        if price_range is not None:
            low, high = price_range
            price = ad.get("price")
            if type(price) is not int or price < low or (high is not None and price > high):
                raise ValueError(f"Nha Tot returned a listing outside price range {price_range}.")


def publication_date(timestamp_ms: int | None) -> str | None:
    if type(timestamp_ms) is not int or timestamp_ms <= 0:
        return None
    try:
        return vietnam_date(datetime.fromtimestamp(timestamp_ms / 1000, VIETNAM_TIMEZONE))
    except (OSError, OverflowError, ValueError):
        return None


def listing_price(ad: dict, transaction: Transaction) -> int | Literal["Thỏa thuận"] | None:
    raw_price = ad.get("price") if type(ad.get("price")) is int else None
    display = ad.get("price_string") or ""
    if display:
        price = total_listing_price(display, transaction, area=ad.get("size"), total_price=raw_price)
        if price is not None or "/" in display:
            return price
    return raw_price


def build_listing(
    ad: dict, scraped_at: str, crawl_run_id: str, transaction: Transaction = "sale"
) -> RawListing:
    listing_id = str(ad["list_id"])
    listing_url = (
        ad.get("share_url") or ad.get("url")
        or f"https://www.nhatot.com/{quote(listing_id, safe='')}.htm"
    )
    return {
        "source": "nhatot",
        "source_listing_id": listing_id,
        "listing_url": listing_url,
        "title": ad.get("subject"),
        "description": ad.get("body"),
        "transaction_type": transaction,
        "property_type": PROPERTY_TYPES.get(str(ad.get("category")), "other"),
        "price": listing_price(ad, transaction),
        "area": ad.get("size"),
        "bedrooms": ad.get("rooms"),
        "province": normalize_province(ad.get("region_name_v3")) or normalize_province(ad.get("region_name")),
        "district": None if ad.get("ward_name_v3") else ad.get("area_name"),
        "ward": ad.get("ward_name_v3") or ad.get("ward_name") or ad.get("sub_area_name"),
        "address": ad.get("address"),
        "address_system": "current" if ad.get("ward_name_v3") else (
            "legacy" if ad.get("area_name") and (ad.get("ward_name") or ad.get("sub_area_name")) else None
        ),
        "published_date": publication_date(ad.get("orig_list_time")),
        "scraped_at": scraped_at,
        "crawl_run_id": crawl_run_id,
    }


def iter_ads(
    pages: int | None,
    page_size: int,
    transaction: Transaction,
    *, wait: Callable[[float], None] = time.sleep,
    on_page: Callable[[bool], None] | None = None,
    on_skipped: Callable[[int], None] | None = None,
    category: int = REAL_ESTATE_CATEGORY, price_range: PriceRange | None = None,
    first_page: tuple[list[dict], int | None, int] | None = None,
) -> Iterator[dict]:
    offset = 0
    seen_pages: set[frozenset[str]] = set()
    for page_number in count(1) if pages is None else range(1, pages + 1):
        if offset >= SEARCH_WINDOW:
            raise ValueError(f"Nha Tot search window reached for {transaction}, category {category}, price {price_range}.")
        if pages is not None:
            print(f"Reading Nha Tot {transaction} page {page_number}/{pages}.", file=sys.stderr, flush=True)
        if first_page is not None:
            ads, total, skipped = first_page
            first_page = None
        else:
            ads, total, skipped = fetch_batch(
                page_size, offset, transaction, category=category, price_range=price_range, wait=wait,
            )
        if on_page is not None:
            on_page(type(total) is int and total == 0)
        if on_skipped is not None and skipped:
            on_skipped(skipped)
        if not ads and not skipped:
            if offset == 0 and total != 0:
                raise ValueError("Nha Tot returned an empty first page without confirming zero listings.")
            return

        if ads:
            validate_ads(ads, transaction, category, price_range)
            page_ids = frozenset(str(ad["list_id"]) for ad in ads)
            if page_ids in seen_pages:
                raise ValueError(f"Nha Tot repeated a {transaction} page at offset {offset}.")
            seen_pages.add(page_ids)
            yield from ads
        offset += len(ads) + skipped
        if type(total) is int and 0 <= total < REPORTED_TOTAL_LIMIT and offset >= total:
            return


class NhaTotCrawler(BaseCrawler):
    source = "nhatot"
    name = "Nha Tot"

    def __init__(
        self, *, transaction: CrawlTransaction = "both",
        pages: int | None = None, page_size: int = 50, limit: int | None = None,
        workers: int = 1,
    ) -> None:
        super().__init__(transaction, workers)
        if any(value is not None and value < 1 for value in (pages, page_size, limit)):
            raise ValueError("Pages, page size, and limit must be positive integers.")
        self.pages = pages
        self.page_size = page_size
        self.limit = limit

    def iter_queries(
        self, transaction: Transaction, category: int, price_range: PriceRange | None = None,
    ) -> Iterator[tuple[int, PriceRange | None, tuple[list[dict], int | None, int]]]:
        ads, total, skipped = fetch_batch(
            self.page_size, 0, transaction, category=category, price_range=price_range, wait=self.wait_before_request,
        )
        validate_ads(ads, transaction, category, price_range)
        if total is None or total < REPORTED_TOTAL_LIMIT:
            yield category, price_range, (ads, total, skipped)
            return
        self.record_page(transaction)
        prices = sorted(ad["price"] for ad in ads if type(ad.get("price")) is int and ad["price"] >= 0)
        if len(prices) != len(ads) or not prices:
            raise ValueError(f"Cannot split Nha Tot {transaction} category {category} by price with missing prices.")
        low, high = price_range if price_range is not None else (0, None)
        if high is not None and low >= high:
            raise ValueError(f"Nha Tot {transaction} category {category} still exceeds the count limit at price {low}.")
        pivot = max(low, prices[len(prices) // 2])
        if high is not None:
            pivot = min(pivot, high - 1)
        print(f"Splitting Nha Tot {transaction} category {category} at price {pivot}.", file=sys.stderr, flush=True)
        yield from self.iter_queries(transaction, category, (low, pivot))
        yield from self.iter_queries(transaction, category, (pivot + 1, high))

    def iter_transaction_ads(
        self, transaction: Transaction, seen: set[str],
    ) -> Iterator[dict]:
        def record_page(empty: bool) -> None:
            self.record_page(transaction, empty=empty)

        def record_skipped(count: int) -> None:
            self.checks[transaction].skipped += count

        def all_ads() -> Iterator[dict]:
            if self.pages is not None or (self.limit is not None and self.limit <= SEARCH_WINDOW):
                yield from iter_ads(
                    self.pages, self.page_size, transaction, wait=self.wait_before_request, on_page=record_page,
                    on_skipped=record_skipped,
                )
                return
            for category in CATEGORY_IDS[transaction]:
                for query_category, price_range, first_page in self.iter_queries(transaction, category):
                    print(f"Reading Nha Tot {transaction} category {query_category}, price {price_range}.", file=sys.stderr, flush=True)
                    yield from iter_ads(
                        None, self.page_size, transaction, wait=self.wait_before_request, on_page=record_page,
                        on_skipped=record_skipped, category=query_category, price_range=price_range, first_page=first_page,
                    )

        ads = all_ads()
        start_count = len(seen)
        for ad in ads:
            self.check_cancelled()
            identifier = str(ad["list_id"])
            if identifier in seen:
                continue
            seen.add(identifier)
            yield ad
            if self.limit is not None and len(seen) - start_count >= self.limit:
                return
        self.checks[transaction].pagination_finished = True

    def crawl(self, now: datetime, run_id: str) -> list[Listing]:
        scraped_at = now.isoformat()

        def summarize_transaction(transaction: Transaction) -> list[Listing]:
            records = []
            try:
                for ad in self.iter_transaction_ads(transaction, set()):
                    record = build_listing(ad, scraped_at, run_id, transaction)
                    if not record["address"]:
                        parts = (ad.get("street_name"), record["ward"], record["district"], record["province"])
                        record["address"] = ", ".join(dict.fromkeys(part.strip() for part in parts if part and part.strip())) or None
                    records.append(record)
            except InterruptedError:
                raise
            except (OSError, ValueError) as error:
                raise PartialCrawlError(error, records) from error
            return records

        seen: dict[str, Listing] = {}
        for group in self.iter_transactions(summarize_transaction):
            for record in group:
                seen.setdefault(record["source_listing_id"], record)
        return list(seen.values())


def main() -> int:
    settings = load_settings()

    parser = argparse.ArgumentParser(description="Fetch Nha Tot real estate listings as a JSON array.")
    parser.add_argument(
        "--transaction", choices=("sale", "rent", "both"), default="both",
        help="Collect sale listings, rental listings, or both (default: both).",
    )
    parser.add_argument(
        "--pages", type=int, help="Visit at most this many pages per transaction. Omit to follow all nationwide pages.",
    )
    parser.add_argument("--page-size", type=int, default=50, help="Listings requested per page (default: 50).")
    parser.add_argument("--output", type=Path, help="Also save a local JSON file at this path.")
    parser.add_argument("--s3-bucket", default=settings.s3_bucket, help="Override S3_BUCKET.")
    args = parser.parse_args()
    if not args.s3_bucket and args.output is None:
        parser.error("Set S3_BUCKET in .env or pass --s3-bucket to upload to S3.")

    try:
        crawler = NhaTotCrawler(
            transaction=args.transaction, pages=args.pages, page_size=args.page_size,
        )
        records = crawler.run(bucket=args.s3_bucket, output=args.output)
    except (OSError, S3UploadError, ValueError) as error:
        parser.exit(1, f"Nha Tot crawl failed: {error}\n")

    if not records:
        print("No Nha Tot listings found.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
