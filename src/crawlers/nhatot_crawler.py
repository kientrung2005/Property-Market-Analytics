import argparse
import json
import sys
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from itertools import count
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from configs.settings import load_settings
from src.crawlers.base_crawler import BaseCrawler
from src.crawlers.raw_listing import CrawlTransaction, Listing, ListingSummary, RawListing, Transaction
from src.storage.s3_client import S3UploadError
from src.utils.listing_utils import USER_AGENT, VIETNAM_TIMEZONE, summarize_listing, vietnam_date


LISTINGS_URL = "https://gateway.chotot.com/v1/public/ad-listing"
REGIONS_URL = "https://gateway.chotot.com/v1/public/web-proxy-api/loadRegions"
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


def fetch_json(url: str) -> object:
    request = Request(url, headers={
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    })
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def fetch_listings(
    region: int | None, page_size: int, offset: int, transaction: Transaction, area: int | None = None
) -> tuple[list[dict], int | None]:
    filters = {
        "cg": REAL_ESTATE_CATEGORY,
        "st": TRANSACTION_CODES[transaction],
        "limit": page_size,
        "o": offset,
    }
    if region is not None:
        filters["region_v2"] = region
    if area is not None:
        filters["area_v2"] = area
    payload = fetch_json(f"{LISTINGS_URL}?{urlencode(filters)}")
    if not isinstance(payload, dict) or not isinstance(payload.get("ads"), list):
        raise ValueError(f"Expected a Nha Tot ads list at offset {offset}.")
    return payload["ads"], payload.get("total")


def fetch_region_areas() -> dict[int, tuple[int, ...]]:
    payload = fetch_json(REGIONS_URL)
    try:
        locations = payload["regionFollowId"]
        regions = locations["entities"]["regions"]
        region_areas = {
            int(region): tuple(map(int, regions[str(region)]["areaOrder"]))
            for region in locations["result"]
        }
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Could not read the Nha Tot region catalogue.") from error
    if not region_areas:
        raise ValueError("The Nha Tot region catalogue is empty.")
    return region_areas


def fetch_listing_detail(listing_id: str) -> dict:
    try:
        payload = fetch_json(f"{LISTINGS_URL}/{quote(listing_id, safe='')}")
    except HTTPError as error:
        if error.code in (404, 410):
            return {}
        raise

    if not isinstance(payload, dict) or not isinstance(payload.get("ad"), dict):
        raise ValueError(f"Invalid Nha Tot detail response for listing {listing_id}.")
    detail = payload["ad"]
    if str(detail.get("list_id")) != listing_id:
        raise ValueError(f"Invalid Nha Tot detail response for listing {listing_id}.")

    attributes = payload.get("ad_params")
    address = attributes.get("address") if isinstance(attributes, dict) else None
    address_value = address.get("value") if isinstance(address, dict) else None
    if isinstance(address_value, str) and address_value.strip():
        detail["address"] = address_value.strip()
    return detail


def publication_date(timestamp_ms: int | None) -> str | None:
    if type(timestamp_ms) is not int or timestamp_ms <= 0:
        return None
    try:
        return vietnam_date(datetime.fromtimestamp(timestamp_ms / 1000, VIETNAM_TIMEZONE))
    except (OSError, OverflowError, ValueError):
        return None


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
        "category": ad.get("category_name"),
        "transaction_type": transaction,
        "property_type": PROPERTY_TYPES.get(str(ad.get("category")), "other"),
        "price": ad.get("price"),
        "area": ad.get("size"),
        "bedrooms": ad.get("rooms"),
        "bathrooms": ad.get("toilets"),
        "direction": ad.get("direction"),
        "legal_status": ad.get("property_legal_document"),
        "furnishing": ad.get("furnishing_sell"),
        "project_name": ad.get("pty_project_name") or ad.get("project_name"),
        "province": ad.get("region_name"),
        "district": ad.get("area_name"),
        "ward": ad.get("ward_name") or ad.get("sub_area_name"),
        "street": ad.get("street_name"),
        "address": ad.get("address"),
        "published_date": publication_date(ad.get("orig_list_time")),
        "listing_status": ad.get("status"),
        "scraped_at": scraped_at,
        "crawl_run_id": crawl_run_id,
    }


def iter_ads(
    region: int | None,
    area: int | None,
    pages: int | None,
    page_size: int,
    transaction: Transaction,
    first_ads: list[dict] | None = None,
    *, wait: Callable[[float], None] = time.sleep,
) -> Iterator[dict]:
    offset = 0
    seen_pages: set[frozenset[str]] = set()
    for page_number in count(1) if pages is None else range(1, pages + 1):
        if offset >= SEARCH_WINDOW:
            raise ValueError(f"Nha Tot search window reached for {transaction}, region {region}, area {area}.")
        if pages is not None:
            print(f"Reading Nha Tot {transaction} page {page_number}/{pages}.", file=sys.stderr, flush=True)
        if first_ads is None:
            wait(1)
            ads, _ = fetch_listings(region, min(page_size, SEARCH_WINDOW - offset), offset, transaction, area)
        else:
            ads, first_ads = first_ads, None
        if not ads:
            return

        listing_ids: set[str] = set()
        for ad in ads:
            if not isinstance(ad, dict) or not ad.get("list_id"):
                raise ValueError(f"Nha Tot returned a listing without list_id at offset {offset}.")
            if ad.get("type") not in (None, TRANSACTION_CODES[transaction]):
                raise ValueError(f"Nha Tot returned an unexpected transaction type at offset {offset}.")
            if region is not None and ad.get("region_v2") not in (None, region):
                raise ValueError(f"Nha Tot returned a listing outside region {region}.")
            if area is not None and ad.get("area_v2") not in (None, area):
                raise ValueError(f"Nha Tot returned a listing outside area {area}.")
            listing_ids.add(str(ad["list_id"]))

        page_ids = frozenset(listing_ids)
        if page_ids in seen_pages:
            raise ValueError(f"Nha Tot repeated a {transaction} page at offset {offset}.")
        seen_pages.add(page_ids)
        yield from ads
        offset += len(ads)


def iter_region_ads(
    region: int, areas: tuple[int, ...], page_size: int, transaction: Transaction,
    *, wait: Callable[[float], None] = time.sleep,
) -> Iterator[dict]:
    wait(1)
    first_ads, total = fetch_listings(region, min(page_size, SEARCH_WINDOW), 0, transaction)
    if total == REPORTED_TOTAL_LIMIT and areas:
        if any(not isinstance(ad, dict) or ad.get("area_v2") not in areas for ad in first_ads):
            raise ValueError(f"The Nha Tot area catalogue does not cover all observed listings in region {region}.")
        for area in areas:
            yield from iter_ads(region, area, None, page_size, transaction, wait=wait)
    else:
        yield from iter_ads(region, None, None, page_size, transaction, first_ads, wait=wait)


class NhaTotCrawler(BaseCrawler):
    source = "nhatot"
    name = "Nha Tot"

    def __init__(
        self, *, transaction: CrawlTransaction = "both", region: int | None = None,
        pages: int | None = None, page_size: int = 30, limit: int | None = None,
        detail_workers: int = 1, list_only: bool = False,
    ) -> None:
        super().__init__(transaction, detail_workers, list_only=list_only)
        if any(value is not None and value < 1 for value in (region, pages, page_size, limit)):
            raise ValueError("Region, pages, page size, and limit must be positive integers.")
        self.region = region
        self.pages = pages
        self.page_size = page_size
        self.limit = limit

    def iter_transaction_ads(
        self, transaction: Transaction, regions: dict[int, tuple[int, ...]], seen: set[str],
    ) -> Iterator[dict]:
        def region_ads() -> Iterator[dict]:
            for region_id, areas in regions.items():
                self.check_cancelled()
                print(f"Reading Nha Tot {transaction} region {region_id}.", file=sys.stderr, flush=True)
                yield from iter_region_ads(region_id, areas, self.page_size, transaction, wait=self.wait_before_request)

        ads = region_ads() if self.pages is None else iter_ads(
            self.region, None, self.pages, self.page_size, transaction, wait=self.wait_before_request,
        )
        start_count = len(seen)
        for ad in ads:
            self.check_cancelled()
            identifier = str(ad["list_id"])
            if identifier in seen:
                continue
            seen.add(identifier)
            yield ad
            if self.limit is not None and len(seen) - start_count >= self.limit:
                break

    def crawl(self, now: datetime, run_id: str) -> list[Listing]:
        scraped_at = now.isoformat()
        regions = fetch_region_areas() if self.pages is None else {}
        if regions and self.region is not None:
            regions = {self.region: regions.get(self.region, ())}

        if self.list_only:
            def summarize_transaction(transaction: Transaction) -> list[ListingSummary]:
                records = []
                for ad in self.iter_transaction_ads(transaction, regions, set()):
                    record = build_listing(ad, scraped_at, run_id, transaction)
                    if not record["address"]:
                        parts = (record["street"], record["ward"], record["district"], record["province"])
                        record["address"] = ", ".join(dict.fromkeys(part.strip() for part in parts if part and part.strip())) or None
                    seller = ad.get("account_name")
                    records.append(summarize_listing(
                        record,
                        seller_name=(seller.strip() or None) if isinstance(seller, str) else None,
                        seller_type="professional" if ad.get("company_ad") is True else None,
                    ))
                return records

            seen: dict[str, Listing] = {}
            for group in self.iter_transactions(summarize_transaction):
                for record in group:
                    seen.setdefault(record["source_listing_id"], record)
            return list(seen.values())

        ads_by_id: dict[str, tuple[dict, Transaction]] = {}
        seen_ids: set[str] = set()
        for transaction in self.transactions:
            for ad in self.iter_transaction_ads(transaction, regions, seen_ids):
                ad.pop("images", None)
                ad.pop("videos", None)
                ads_by_id[str(ad["list_id"])] = ad, transaction

        records: list[Listing] = []
        details_needed = sum(not ad.get("address") for ad, _ in ads_by_id.values())
        details_checked = 0
        if details_needed:
            print(f"Checking missing addresses for {details_needed} Nha Tot listings.", file=sys.stderr, flush=True)
        def load_listing(item: tuple[dict, Transaction]) -> tuple[RawListing, bool]:
            ad, transaction = item
            needs_address = not ad.get("address")
            if needs_address:
                self.wait_before_request(0.7)
                for field, value in fetch_listing_detail(str(ad["list_id"])).items():
                    if field not in {"images", "videos"} and ad.get(field) in (None, "", [], {}):
                        ad[field] = value
            return build_listing(ad, scraped_at, run_id, transaction), needs_address

        ads_in_order = (ads_by_id.pop(listing_id) for listing_id in tuple(ads_by_id))
        for record, checked_address in self.iter_parallel(ads_in_order, load_listing):
            if checked_address:
                details_checked += 1
                if details_checked % 25 == 0 or details_checked == details_needed:
                    print(f"Checked {details_checked}/{details_needed} Nha Tot listing details.", file=sys.stderr, flush=True)
            records.append(record)
        return records


def main() -> int:
    settings = load_settings()

    parser = argparse.ArgumentParser(description="Fetch Nha Tot real estate listings as a JSON array.")
    parser.add_argument(
        "--region", type=int, help="Restrict to one region code (default: nationwide).",
    )
    parser.add_argument(
        "--transaction", choices=("sale", "rent", "both"), default="both",
        help="Collect sale listings, rental listings, or both (default: both).",
    )
    parser.add_argument(
        "--pages", type=int, help="Visit at most this many pages per transaction. Omit to crawl by region.",
    )
    parser.add_argument("--page-size", type=int, default=30, help="Listings requested per page (default: 30).")
    parser.add_argument("--output", type=Path, help="Also save a local JSON file at this path.")
    parser.add_argument("--list-only", action="store_true", help="Collect fields from listing pages without fetching details.")
    parser.add_argument("--s3-bucket", default=settings.s3_bucket, help="Override S3_BUCKET.")
    args = parser.parse_args()
    if not args.s3_bucket and args.output is None:
        parser.error("Set S3_BUCKET in .env or pass --s3-bucket to upload to S3.")

    try:
        crawler = NhaTotCrawler(
            transaction=args.transaction, region=args.region, pages=args.pages, page_size=args.page_size,
            list_only=args.list_only,
        )
        records = crawler.run(bucket=args.s3_bucket, output=args.output)
    except (OSError, S3UploadError, ValueError) as error:
        parser.exit(1, f"Nha Tot crawl failed: {error}\n")

    if not records:
        print("No Nha Tot listings found.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
