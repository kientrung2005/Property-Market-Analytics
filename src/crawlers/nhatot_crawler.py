import argparse
import json
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from configs.settings import load_settings
from src.crawlers.raw_listing import RawListing
from src.storage.s3_client import S3UploadError, upload_json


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
VIETNAM_TIMEZONE = timezone(timedelta(hours=7))
Transaction = Literal["sale", "rent"]
TRANSACTION_CODES: dict[Transaction, str] = {"sale": "s", "rent": "u"}


def fetch_json(url: str) -> object:
    request = Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "Property-Market-Analytics/1.0",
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


def vietnam_date(timestamp_ms: int | None) -> str | None:
    if type(timestamp_ms) is not int or timestamp_ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(timestamp_ms / 1000, VIETNAM_TIMEZONE).date().isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def media_urls(items: list | None) -> list[str]:
    if not isinstance(items, list):
        return []

    urls = []
    for item in items:
        url = item.get("url") if isinstance(item, dict) else item
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            urls.append(url)
    return urls


def build_listing(
    ad: dict, scraped_at: str, crawl_run_id: str, transaction: Transaction = "sale"
) -> RawListing:
    listing_id = str(ad["list_id"])
    listing_url = (
        ad.get("share_url") or ad.get("url")
        or f"https://www.nhatot.com/{quote(listing_id, safe='')}.htm"
    )
    videos = media_urls(ad.get("videos"))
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
        "balcony_direction": ad.get("balconydirection"),
        "legal_status": ad.get("property_legal_document"),
        "furnishing": ad.get("furnishing_sell"),
        "project_name": ad.get("pty_project_name") or ad.get("project_name"),
        "province": ad.get("region_name"),
        "district": ad.get("area_name"),
        "ward": ad.get("ward_name") or ad.get("sub_area_name"),
        "street": ad.get("street_name"),
        "address": ad.get("address"),
        "latitude": ad.get("latitude"),
        "longitude": ad.get("longitude"),
        "published_date": vietnam_date(ad.get("orig_list_time")),
        "listing_status": ad.get("status"),
        "image_urls": media_urls(ad.get("images")) or None,
        "video_url": videos[0] if videos else None,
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
) -> Iterator[dict]:
    offset = 0
    seen_pages: set[frozenset[str]] = set()
    for _ in count() if pages is None else range(pages):
        if offset >= SEARCH_WINDOW:
            raise ValueError(f"Nha Tot search window reached for {transaction}, region {region}, area {area}.")
        if first_ads is None:
            time.sleep(1)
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


def iter_region_ads(region: int, areas: tuple[int, ...], page_size: int, transaction: Transaction) -> Iterator[dict]:
    time.sleep(1)
    first_ads, total = fetch_listings(region, min(page_size, SEARCH_WINDOW), 0, transaction)
    if total == REPORTED_TOTAL_LIMIT and areas:
        if any(not isinstance(ad, dict) or ad.get("area_v2") not in areas for ad in first_ads):
            raise ValueError(f"The Nha Tot area catalogue does not cover all observed listings in region {region}.")
        for area in areas:
            yield from iter_ads(region, area, None, page_size, transaction)
    else:
        yield from iter_ads(region, None, None, page_size, transaction, first_ads)


def crawl_listings(
    region: int | None,
    pages: int | None,
    page_size: int,
    transaction: Literal["sale", "rent", "both"] = "sale",
) -> list[RawListing]:
    if page_size < 1 or (pages is not None and pages < 1) or (region is not None and region < 1):
        raise ValueError("Region, pages, and page size must be positive integers.")

    scraped_at = datetime.now(UTC).isoformat()
    crawl_run_id = uuid4().hex
    ads_by_id: dict[str, tuple[dict, Transaction]] = {}
    transactions = TRANSACTION_CODES if transaction == "both" else (transaction,)
    if pages is None:
        regions = fetch_region_areas()
        if region is not None:
            regions = {region: regions.get(region, ())}

    for listing_transaction in transactions:
        if pages is None:
            ads = (
                ad
                for region_id, areas in regions.items()
                for ad in iter_region_ads(region_id, areas, page_size, listing_transaction)
            )
        else:
            ads = iter_ads(region, None, pages, page_size, listing_transaction)
        for ad in ads:
            ads_by_id.setdefault(str(ad["list_id"]), (ad, listing_transaction))

    records: list[RawListing] = []
    for listing_id, (ad, listing_transaction) in ads_by_id.items():
        if not ad.get("address"):
            time.sleep(0.7)
            for field, value in fetch_listing_detail(listing_id).items():
                if ad.get(field) in (None, "", [], {}):
                    ad[field] = value
        records.append(build_listing(ad, scraped_at, crawl_run_id, listing_transaction))
    return records


def serialize_listings(records: list[RawListing]) -> bytes:
    for record in records:
        if record.keys() != RawListing.__required_keys__:
            raise ValueError("Raw listing fields must match src.crawlers.raw_listing.RawListing.")

    document = json.dumps(records, ensure_ascii=False, indent=2, allow_nan=False)
    return (document + "\n").encode("utf-8")


def write_json(records: list[RawListing], output: Path) -> bytes:
    content = serialize_listings(records)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp_dir:
        staged_output = Path(temp_dir) / output.name
        staged_output.write_bytes(content)
        staged_output.replace(output)
    return content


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
    parser.add_argument("--s3-bucket", default=settings.s3_bucket, help="Override S3_BUCKET.")
    args = parser.parse_args()
    if not args.s3_bucket and args.output is None:
        parser.error("Set S3_BUCKET in .env or pass --s3-bucket to upload to S3.")

    try:
        records = crawl_listings(args.region, args.pages, args.page_size, args.transaction)
        if args.output is None:
            content = serialize_listings(records)
        else:
            content = write_json(records, args.output)
            print(f"Wrote {len(records)} Nha Tot listings to {args.output}", file=sys.stderr)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Nha Tot crawl failed: {error}\n")

    if not records:
        print("No Nha Tot listings found.", file=sys.stderr)
    elif args.s3_bucket:
        first_record = records[0]
        scraped_at = datetime.fromisoformat(first_record["scraped_at"])
        crawl_date = scraped_at.astimezone(VIETNAM_TIMEZONE).date().isoformat()
        key = f"raw/nhatot/date={crawl_date}/{first_record['crawl_run_id']}.json"
        try:
            s3_uri = upload_json(args.s3_bucket, key, content)
        except S3UploadError as error:
            parser.exit(1, f"S3 upload to s3://{args.s3_bucket}/{key} failed: {error}\n")
        print(f"Uploaded {len(records)} Nha Tot listings to {s3_uri}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
