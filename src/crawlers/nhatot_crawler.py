import argparse
import json
import sys
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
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
HO_CHI_MINH_REGION = 13000
APARTMENT_CATEGORY = 1010
VIETNAM_TIMEZONE = timezone(timedelta(hours=7))


def fetch_json(url: str) -> object:
    request = Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "Property-Market-Analytics/1.0",
    })
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def fetch_listings(region: int, page_size: int, offset: int) -> list[dict]:
    query = urlencode({
        "region_v2": region,
        "cg": APARTMENT_CATEGORY,
        "st": "s",
        "limit": page_size,
        "o": offset,
    })
    payload = fetch_json(f"{LISTINGS_URL}?{query}")
    ads = payload.get("ads") if isinstance(payload, dict) else None
    if not isinstance(ads, list):
        raise ValueError(f"Expected a Nha Tot ads list at offset {offset}.")
    return ads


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


def build_listing(ad: dict, scraped_at: str, crawl_run_id: str) -> RawListing:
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
        "transaction_type": "sale",
        "property_type": "apartment",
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


def crawl_listings(region: int, pages: int, page_size: int) -> list[RawListing]:
    if min(region, pages, page_size) < 1:
        raise ValueError("Region, pages, and page size must be positive integers.")

    scraped_at = datetime.now(UTC).isoformat()
    crawl_run_id = uuid4().hex
    records: dict[str, RawListing] = {}
    offset = 0

    for _ in range(pages):
        if offset:
            time.sleep(1)
        ads = fetch_listings(region, page_size, offset)
        if not ads:
            break

        for ad in ads:
            if not isinstance(ad, dict) or not ad.get("list_id"):
                raise ValueError(f"Nha Tot returned a listing without list_id at offset {offset}.")
            listing_id = str(ad["list_id"])
            if listing_id in records:
                continue

            if not ad.get("address"):
                time.sleep(0.7)
                for field, value in fetch_listing_detail(listing_id).items():
                    if ad.get(field) in (None, "", [], {}):
                        ad[field] = value
            records[listing_id] = build_listing(ad, scraped_at, crawl_run_id)
        offset += len(ads)

    return list(records.values())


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

    parser = argparse.ArgumentParser(description="Fetch Nha Tot apartment sale listings as a JSON array.")
    parser.add_argument(
        "--region", type=int, default=HO_CHI_MINH_REGION,
        help="Region code (default: 13000, Ho Chi Minh City).",
    )
    parser.add_argument("--pages", type=int, default=1, help="Maximum pages to request (default: 1).")
    parser.add_argument("--page-size", type=int, default=30, help="Listings requested per page (default: 30).")
    parser.add_argument("--output", type=Path, help="Also save a local JSON file at this path.")
    parser.add_argument("--s3-bucket", default=settings.s3_bucket, help="Override S3_BUCKET.")
    args = parser.parse_args()
    if not args.s3_bucket and args.output is None:
        parser.error("Set S3_BUCKET in .env or pass --s3-bucket to upload to S3.")

    try:
        records = crawl_listings(args.region, args.pages, args.page_size)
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
