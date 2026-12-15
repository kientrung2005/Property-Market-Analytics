import argparse
import json
import re
import sys
from collections.abc import Iterator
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
PROPERTY_TYPES = {
    "can-ho-chung-cu": "apartment",
    "condotel": "apartment",
    "nha-rieng": "house",
    "nha-mat-pho": "house",
    "nha-biet-thu-lien-ke": "house",
    "dat": "land",
    "dat-nen-du-an": "land",
    "nha-tro-phong-tro": "room",
    "van-phong": "commercial",
    "cua-hang-ki-ot": "commercial",
    "kho-nha-xuong": "commercial",
    "shophouse-nha-pho-thuong-mai": "commercial",
}
PAGE_LIMIT = 500
FILTER_GROUPS = (
    ("province", "provinces", "province"),
    ("type", "property_types", "property_type"),
    ("district", "districts", "district"),
)


class CrawlError(RuntimeError):
    pass


def published_date(value: str | None) -> str | None:
    if isinstance(value, str) and value:
        try:
            return datetime.strptime(value, "%d/%m/%Y").date().isoformat()
        except ValueError:
            pass
    return None


def fetch_api(path: str, filters: dict[str, str | int]) -> dict:
    request = Request(f"{LISTINGS_API}{path}?{urlencode(filters)}", headers={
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

    if not isinstance(payload, dict):
        raise CrawlError("DuLieu.dev returned a response in an unexpected format.")
    return payload


def listing_rows(payload: dict) -> list[dict]:
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise CrawlError("DuLieu.dev did not return a listing array.")
    return rows


def snapshot_rows(filters: dict[str, str | int], total: int, depth: int = 0) -> Iterator[dict]:
    if total == 0:
        return
    if total <= PAGE_LIMIT:
        payload = fetch_api("", filters | {"limit": total})
        rows = listing_rows(payload)
        if len(rows) != total or (payload.get("meta") or {}).get("total") != total:
            raise CrawlError(f"DuLieu.dev did not return all {total} listings for {filters}.")
        for row in rows:
            if not isinstance(row, dict) or any(
                parameter in filters and row.get(field) != filters[parameter]
                for parameter, _, field in FILTER_GROUPS
            ):
                raise CrawlError(f"DuLieu.dev returned a listing outside {filters}.")
            yield row
        return

    if depth >= len(FILTER_GROUPS):
        raise CrawlError(f"DuLieu.dev has more than {PAGE_LIMIT} listings for {filters}.")

    parameter, group, field = FILTER_GROUPS[depth]
    data = fetch_api("/facets", filters).get("data")
    buckets = data.get(group) if isinstance(data, dict) else None
    if not isinstance(buckets, list) or any(
        not isinstance(bucket, dict)
        or not isinstance(bucket.get(field), str)
        or not bucket[field]
        or type(bucket.get("count")) is not int
        or bucket["count"] <= 0
        for bucket in buckets
    ):
        raise CrawlError(f"DuLieu.dev did not return valid {group} totals for {filters}.")
    if sum(bucket["count"] for bucket in buckets) != total:
        raise CrawlError(f"DuLieu.dev {group} totals do not account for all listings in {filters}.")
    for bucket in buckets:
        yield from snapshot_rows(filters | {parameter: bucket[field]}, bucket["count"], depth + 1)


def crawl_api_listings(
    limit: int | None,
    transaction_type: Literal["sale", "rent"],
    scraped_at: str,
    run_id: str,
) -> list[RawListing]:
    api_transaction, price_unit = TRANSACTIONS[transaction_type]
    filters: dict[str, str | int] = {"source": "batdongsan.com.vn", "transaction": api_transaction}
    total = None
    if limit is None:
        meta = fetch_api("", filters | {"limit": 1}).get("meta") or {}
        total, snapshot_date = meta.get("total"), meta.get("snapshot_date")
        if type(total) is not int or total < 0 or not snapshot_date:
            raise CrawlError("DuLieu.dev did not report the latest snapshot date and total.")
        rows = snapshot_rows(filters | {"date": snapshot_date}, total)
    else:
        rows = listing_rows(fetch_api("", filters | {"limit": limit}))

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
            "property_type": PROPERTY_TYPES.get(str(row.get("property_type")), "other"),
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
    if total is not None and len(records) != total:
        raise CrawlError(f"DuLieu.dev returned {len(records)} unique listings out of {total}.")
    return list(records.values())


def main() -> int:
    parser = argparse.ArgumentParser(description="Read Batdongsan.com.vn real estate listings via DuLieu.dev.")
    parser.add_argument("--transaction", choices=("sale", "rent", "both"), default="both",
                        help="Collect sale listings, rental listings, or both.")
    parser.add_argument("--limit", type=int, help="Maximum listings per transaction type. Omit for the full available snapshot.")
    args = parser.parse_args()
    if args.limit is not None and not 1 <= args.limit <= PAGE_LIMIT:
        parser.error(f"--limit must be between 1 and {PAGE_LIMIT}.")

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
