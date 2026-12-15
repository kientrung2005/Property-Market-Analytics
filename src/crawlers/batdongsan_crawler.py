import argparse
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.crawlers.raw_listing import RawListing


LISTINGS_API = "https://dulieu.dev/api/realestate"
LISTING_HOSTS = ("batdongsan.com.vn", "www.batdongsan.com.vn")
LISTING_ID = re.compile(r"-pr(\d+)/?$")
TRANSACTIONS = {
    "sale": ("ban", "total"),
    "rent": ("cho-thue", "per_month"),
}


class CrawlError(RuntimeError):
    pass


def published_date(value: str | None) -> str | None:
    if isinstance(value, str) and value:
        try:
            return datetime.strptime(value, "%d/%m/%Y").date().isoformat()
        except ValueError:
            pass
    return None


def crawl_api_listings(
    limit: int,
    transaction_type: Literal["sale", "rent"],
    scraped_at: str,
    run_id: str,
) -> list[RawListing]:
    api_transaction, price_unit = TRANSACTIONS[transaction_type]
    query = urlencode({
        "source": "batdongsan.com.vn",
        "type": "can-ho-chung-cu",
        "transaction": api_transaction,
        "limit": limit,
    })
    request = Request(f"{LISTINGS_API}?{query}", headers={
        "Accept": "application/json",
        "User-Agent": "Property-Market-Analytics/1.0",
    })
    try:
        with urlopen(request, timeout=20) as response:
            if response.headers.get_content_type() != "application/json":
                raise CrawlError("DuLieu.dev did not return JSON.")
            payload = json.load(response)
    except HTTPError as error:
        raise CrawlError(f"DuLieu.dev returned HTTP {error.code}.") from error

    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise CrawlError("DuLieu.dev did not return a listing array.")

    records: dict[str, RawListing] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise CrawlError("DuLieu.dev returned a listing in an unexpected format.")
        listing_id = str(row.get("listing_id") or "")
        listing_url = row.get("url")
        link = urlsplit(listing_url) if isinstance(listing_url, str) else None
        match = LISTING_ID.search(link.path) if link else None
        if (
            row.get("source") != "batdongsan.com.vn"
            or row.get("transaction") != api_transaction
            or row.get("property_type") != "can-ho-chung-cu"
            or link is None
            or link.scheme != "https"
            or link.hostname not in LISTING_HOSTS
            or match is None
            or match[1] != listing_id
        ):
            raise CrawlError("DuLieu.dev returned a listing outside the requested filters.")
        if listing_id in records:
            continue

        images = row.get("images")
        image_urls = [
            image for image in images if isinstance(image, str) and image.startswith("https://")
        ] if isinstance(images, list) else []
        records[listing_id] = {
            "source": "batdongsan",
            "source_listing_id": listing_id,
            "listing_url": listing_url,
            "title": row.get("title"),
            "description": None,
            "category": row.get("type_name"),
            "transaction_type": transaction_type,
            "property_type": "apartment",
            "price": row.get("price_value") if row.get("price_unit") == price_unit else None,
            "area": row.get("area"),
            "bedrooms": row.get("bedrooms"),
            "bathrooms": row.get("bathrooms"),
            "direction": None,
            "balcony_direction": None,
            "legal_status": None,
            "furnishing": None,
            "project_name": None,
            "province": row.get("province"),
            "district": row.get("district"),
            "ward": row.get("ward"),
            "street": None,
            "address": row.get("location"),
            "latitude": row.get("lat"),
            "longitude": row.get("lng"),
            "published_date": published_date(row.get("posted_label")),
            "listing_status": None,
            "image_urls": image_urls or None,
            "video_url": None,
            "scraped_at": scraped_at,
            "crawl_run_id": run_id,
        }
        if len(records) == limit:
            break
    return list(records.values())


def main() -> int:
    parser = argparse.ArgumentParser(description="Read Batdongsan.com.vn apartment listings via DuLieu.dev.")
    parser.add_argument("--transaction", choices=("sale", "rent", "both"), default="both",
                        help="Collect sale listings, rental listings, or both.")
    parser.add_argument("--limit", type=int, default=10, help="Maximum listings per transaction type.")
    args = parser.parse_args()
    if not 1 <= args.limit <= 500:
        parser.error("--limit must be between 1 and 500.")

    try:
        scraped_at = datetime.now(UTC).isoformat()
        run_id = uuid4().hex
        transaction_types = TRANSACTIONS if args.transaction == "both" else (args.transaction,)
        records = [
            record
            for transaction_type in transaction_types
            for record in crawl_api_listings(args.limit, transaction_type, scraped_at, run_id)
        ]
        if any(record.keys() != RawListing.__required_keys__ for record in records):
            raise ValueError("Raw listing fields must match src.crawlers.raw_listing.RawListing.")
        document = json.dumps(records, ensure_ascii=False, indent=2, allow_nan=False)
        sys.stdout.buffer.write((document + "\n").encode("utf-8"))
    except (CrawlError, OSError, ValueError) as error:
        parser.exit(1, f"Batdongsan.com.vn crawl stopped: {error}\n")
    print(f"Read {len(records)} Batdongsan.com.vn listings via DuLieu.dev.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
