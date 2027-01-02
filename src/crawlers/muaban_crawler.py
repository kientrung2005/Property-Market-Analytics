import argparse
import json
import re
import sys
from collections.abc import Callable, Iterator
from datetime import datetime
from itertools import count
from math import ceil
from pathlib import Path
from time import sleep
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, SoupStrainer

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from configs.settings import load_settings
from src.crawlers.base_crawler import BaseCrawler, PartialCrawlError
from src.crawlers.raw_listing import CrawlTransaction, Listing, RawListing, Transaction
from src.storage.s3_client import S3UploadError
from src.utils.listing_utils import REQUEST_RETRIES, area_from_display, fetch_html, is_negotiable_price, price_units, total_listing_price, vietnam_date
from src.utils.location_utils import normalize_admin, normalize_province, province_key


BASE_URL = "https://muaban.net"
HOSTS = {"muaban.net", "www.muaban.net"}
LISTINGS_PER_PAGE = 20
SEARCH_WINDOW = 1000
SECTIONS = {
    "sale": ("/bat-dong-san/ban-nha-dat-chung-cu", 169),
    "rent": ("/bat-dong-san/cho-thue-nha-dat", 46),
}
PROPERTY_TYPES = {
    42: "land",
    43: "house",
    1614: "room",
    2536: "apartment",
    2811: "house",
    2812: "apartment",
    2814: "commercial",
}
CATEGORY_GROUPS = {
    "room": ("phòng trọ", "nhà trọ", "ở ghép"),
    "commercial": ("văn phòng", "mặt bằng", "kho", "xưởng", "nhà xưởng", "nhà hàng", "khách sạn", "cửa hàng", "ki-ốt", "shophouse"),
    "apartment": ("căn hộ", "chung cư", "tập thể", "cư xá"),
    "house": ("nhà", "biệt thự"),
    "land": ("đất", "trang trại"),
}
LISTING_ID = re.compile(r"-id(\d+)/?$")
LISTING_DATA = SoupStrainer("script", id="__NEXT_DATA__")


def fetch_payload(url: str, wait: Callable[[float], None] = sleep, *, interval: float = 1) -> dict:
    page = BeautifulSoup(fetch_html(url, HOSTS, wait=wait, interval=interval), "html.parser", parse_only=LISTING_DATA)

    script = page.find("script", id="__NEXT_DATA__")
    if script is None:
        raise ValueError(f"Muaban.net returned a page without listing data at {url}.")
    payload = json.loads(script.get_text())
    props = payload.get("props") if isinstance(payload, dict) else None
    if not isinstance(props, dict) or not isinstance(props.get("pageProps"), dict):
        raise ValueError(f"Muaban.net returned invalid listing data at {url}.")
    return payload


def clean_text(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return None


def parameters(entry: dict) -> dict[str, str]:
    return {
        label: value
        for parameter in entry.get("parameters") or []
        if isinstance(parameter, dict)
        and (label := clean_text(parameter.get("label")))
        and (value := clean_text(parameter.get("value")))
    }


def listing_price(entry: dict, transaction: Transaction, area: object = None) -> int | Literal["Thỏa thuận"] | None:
    price = entry.get("price")
    display = clean_text(entry.get("price_display")) or ""
    if is_negotiable_price(display):
        return "Thỏa thuận"
    if not display:
        return None
    if area is None:
        attributes = [a.get("value", "") for a in entry.get("attributes") or [] if isinstance(a, dict)]
        area = listing_area(attributes, parameters(entry))
    if transaction == "rent" and not any(unit in ("tháng", "1tháng") for unit in price_units(display)):
        return None
    return total_listing_price(display, transaction, area=area, total_price=price)


def listing_area(attributes: list[str], fields: dict[str, str]) -> float | None:
    for value in [*attributes, fields.get("Diện tích đất", ""), fields.get("Diện tích sử dụng", "")]:
        if (area := area_from_display(value)) is not None:
            return area
    return None


def room_count(value: str | None, attributes: list[str], suffix: str) -> int | None:
    match = re.fullmatch(r"(\d+)(?:\s*(?:phòng(?:\s+(?:ngủ|vệ sinh))?|PN|WC))?", value or "", re.IGNORECASE)
    if match:
        return int(match[1])
    for attribute in attributes:
        if match := re.fullmatch(rf"(\d+)\s*{suffix}", attribute, re.IGNORECASE):
            return int(match[1])
    return None


def property_type(entry: dict, category: str | None) -> str:
    if group := PROPERTY_TYPES.get(entry.get("property_type")):
        return group
    label = (category or "").casefold()
    return next((group for group, prefixes in CATEGORY_GROUPS.items() if label.startswith(prefixes)), "other")


def admin_areas(entry: dict, transaction: Transaction) -> tuple[str | None, str | None, str | None]:
    merged_address = clean_text(entry.get("merge_address"))
    if merged_address:
        parts = [part.strip() for part in merged_address.split(",") if part.strip()]
        province = normalize_province(parts[-1]) if parts else None
        if province:
            ward = next((name for part in parts[:-1] if (name := normalize_admin(part, "ward"))), None)
            if ward:
                district = next((name for part in parts[:-1] if (name := normalize_admin(part, "district"))), None)
                return province, district, ward
    location = clean_text(entry.get("location")) or ""
    names = [part.strip() for part in location.split(",")]
    section = SECTIONS[transaction][0]
    links = [
        crumb for crumb in entry.get("breadcrumbs") or []
        if isinstance(crumb, dict) and (clean_text(crumb.get("url")) or "").startswith(section + "-")
    ]
    province = (
        normalize_province(links[0].get("loc")) or normalize_province(links[0].get("name"))
    ) if links else None
    if not province and entry.get("city_id") is not None:
        province = next((
            name for place in entry.get("locations_display") or []
            if isinstance(place, dict) and place.get("id") == entry["city_id"]
            and (name := normalize_province(place.get("name")))
        ), None)
    names.extend(name for crumb in links[1:] if (name := clean_text(crumb.get("name"))))
    names.extend(name for place in entry.get("locations_display") or []
                 if isinstance(place, dict) and (name := clean_text(place.get("name"))))
    if not province:
        province = next((name for part in reversed(names) if (name := normalize_province(part))), None)
    district = next((normalized for name in names if normalize_province(name) is None
                     and (normalized := normalize_admin(name, "district"))), None)
    ward = next((normalized for name in names if (normalized := normalize_admin(name, "ward"))), None)
    return province, district, ward


def publication_date(value: object) -> str | None:
    if isinstance(value, str) and value:
        try:
            return vietnam_date(datetime.fromisoformat(value))
        except ValueError:
            pass
    return None


def build_listing(
    entry: dict, url: str, transaction: Transaction, scraped_at: str, run_id: str,
) -> RawListing:
    fields = parameters(entry)
    attributes = [
        value for attribute in entry.get("attributes") or []
        if isinstance(attribute, dict) and (value := clean_text(attribute.get("value")))
    ]
    category = (
        fields.get("Loại hình bất động sản") or fields.get("Loại hình căn hộ")
        or fields.get("Loại hình nhà ở") or fields.get("Loại hình đất") or clean_text(entry.get("category_name"))
    )
    province, district, ward = admin_areas(entry, transaction)
    area = listing_area(attributes, fields)
    description = clean_text(entry.get("summary"))
    merged_address = clean_text(entry.get("merge_address"))
    merged_parts = [part.strip() for part in (merged_address or "").split(",") if part.strip()]
    merged_province = normalize_province(merged_parts[-1]) if merged_parts else None
    merged_ward = next((name for part in merged_parts[:-1] if (name := normalize_admin(part, "ward"))), None)
    province_names = {province_key(merged_province)} if merged_province else set()
    if merged_province == "Hồ Chí Minh":
        province_names.update(("hcm", "saigon"))
    current_address = bool(
        merged_parts and province_key(merged_parts[-1]) in province_names
        and not any(re.match(r"^(quận|huyện|thị xã|thành phố|tp[.]|q[.]|h[.]|tx[.])", part, re.I)
                    for part in merged_parts[:-1])
    )

    return {
        "source": "muaban",
        "source_listing_id": str(entry["id"]),
        "listing_url": url,
        "title": clean_text(entry.get("title")),
        "description": description or None,
        "transaction_type": transaction,
        "property_type": property_type(entry, category),
        "price": listing_price(entry, transaction, area),
        "area": area,
        "bedrooms": room_count(fields.get("Số phòng ngủ"), attributes, "PN"),
        "province": province,
        "district": district,
        "ward": ward,
        "address": merged_address or clean_text(entry.get("address")) or clean_text(entry.get("location")),
        "address_system": "current" if current_address and merged_ward and ward == merged_ward and district is None else None,
        "published_date": publication_date(entry.get("publish_at")),
        "scraped_at": scraped_at,
        "crawl_run_id": run_id,
    }


class MuabanCrawler(BaseCrawler):
    source = "muaban"
    name = "Muaban.net"

    def __init__(
        self, *, transaction: CrawlTransaction = "both", start_page: int = 1, pages: int | None = 1,
        limit: int | None = None, workers: int = 1,
    ) -> None:
        super().__init__(transaction, workers)
        if start_page < 1 or (pages is not None and pages < 1) or (limit is not None and limit < 1):
            raise ValueError("--start-page, --pages and --limit must be positive.")
        self.start_page = start_page
        self.pages = pages
        self.limit = limit

    def load_page(self, url: str, number: int) -> dict:
        self.check_cancelled()
        print(f"Reading Muaban.net page {number} at {url}.", file=sys.stderr, flush=True)
        payload = fetch_payload(url, self.wait_before_request, interval=1)
        if str(payload.get("query", {}).get("page") or 1) != str(number):
            raise ValueError(f"Muaban.net returned the wrong page for {url}.")
        group = payload["props"]["pageProps"].get("classified")
        if not isinstance(group, dict) or not isinstance(group.get("items"), list):
            raise ValueError(f"Muaban.net returned no listing array at {url}.")
        if group["items"] and group.get("total") == 0:
            raise ValueError(f"Muaban.net returned listings in an allegedly empty group at {url}.")
        if not group["items"] and type(group.get("total")) is int and group["total"] > (number - 1) * LISTINGS_PER_PAGE:
            raise ValueError(f"Muaban.net returned an unexpected empty page at {url}.")
        return payload

    def iter_listing_pages(self, transaction: Transaction) -> Iterator[tuple[int, str, dict | None]]:
        section = SECTIONS[transaction][0]
        root_url = BASE_URL + section
        first_url = root_url + (f"?page={self.start_page}" if self.start_page > 1 else "")
        first = self.load_listing_page(lambda: self.load_page(first_url, self.start_page), first_url)
        root_total = first["props"]["pageProps"]["classified"].get("total")
        self.checks[transaction].empty_result = type(root_total) is int and root_total == 0
        full_crawl = (
            self.pages is None and self.start_page == 1
            and (self.limit is None or self.limit > SEARCH_WINDOW)
        )

        def pages(url: str, first_payload: dict, ancestors: frozenset[str]) -> Iterator[tuple[int, str, dict | None]]:
            props = first_payload["props"]["pageProps"]
            total = props["classified"].get("total")
            total = total if type(total) is int and total >= 0 else None
            if full_crawl and total is not None and total > SEARCH_WINDOW:
                filters = props.get("filterResult", {}).get("filters", {})
                children = []
                field = None
                for kind in ("city", "district", "ward"):
                    candidate_field = f"{kind}_id"
                    if candidate_field in filters:
                        continue
                    group = props.get("quicklink", {}).get(kind, {})
                    candidates = group.get("items", []) if isinstance(group, dict) else []
                    if candidates:
                        children, field = candidates, candidate_field
                        break
                if not children:
                    raise ValueError(f"Muaban.net cannot split {total} listings below its search window at {url}.")
                print(f"Splitting Muaban.net {transaction}: {total} listings at {url}.", file=sys.stderr, flush=True)
                visited = set()
                available = 0
                for child in children:
                    child_url = urljoin(BASE_URL, child.get("url") or "")
                    parsed = urlsplit(child_url)
                    if (
                        parsed.scheme != "https" or parsed.hostname not in HOSTS
                        or not parsed.path.startswith(section + "-") or parsed.query or parsed.fragment
                        or child_url in ancestors or not child.get("id")
                    ):
                        raise ValueError(f"Invalid Muaban.net partition URL: {child_url}.")
                    if child_url in visited:
                        continue
                    visited.add(child_url)
                    try:
                        payload = self.load_listing_page(lambda: self.load_page(child_url, 1), child_url)
                    except HTTPError as error:
                        if error.code not in (404, 410):
                            raise
                        code = error.code
                        error.close()
                        self.checks[transaction].skipped_pages += 1
                        print(
                            f"Warning: skipping unavailable Muaban.net area link "
                            f"(HTTP {code}): {child_url}.", file=sys.stderr, flush=True,
                        )
                        continue
                    actual = payload["props"]["pageProps"].get("filterResult", {}).get("filters", {})
                    required = {key: value["id"] for key, value in filters.items() if key in ("city_id", "district_id", "ward_id")}
                    required[field] = child["id"]
                    if any(actual.get(key, {}).get("id") != value for key, value in required.items()):
                        raise ValueError(f"Muaban.net did not apply the requested location filters at {child_url}.")
                    available += 1
                    yield from pages(child_url, payload, ancestors | {child_url})
                if not available:
                    raise ValueError(f"Muaban.net returned no available area links at {url}.")
                return

            yield self.start_page, url + (f"?page={self.start_page}" if self.start_page > 1 else ""), first_payload
            if not props["classified"]["items"]:
                return
            end_page = self.start_page + self.pages - 1 if self.pages is not None else None
            if total is not None:
                last_page = max(self.start_page, ceil(total / LISTINGS_PER_PAGE))
                end_page = min(end_page, last_page) if end_page is not None else last_page
            numbers = count(self.start_page + 1) if end_page is None else range(self.start_page + 1, end_page + 1)

            def load(number: int) -> tuple[int, str, dict | None]:
                page_url = url + f"?page={number}"
                payload = self.load_listing_page(
                    lambda: self.load_page(page_url, number), page_url, skip_unavailable=end_page is not None,
                )
                return number, page_url, payload

            results = self.iter_parallel(numbers, load) if self.workers > 1 and total is not None else map(load, numbers)
            for number, page_url, payload in results:
                yield number, page_url, payload
                if payload is not None and not payload["props"]["pageProps"]["classified"]["items"]:
                    return

        yield from pages(root_url, first, frozenset({root_url}))

    def crawl(self, now: datetime, run_id: str) -> list[Listing]:
        return list({
            record["source_listing_id"]: record
            for group in self.iter_transactions(lambda transaction: self.crawl_transaction(transaction, now, run_id))
            for record in group
        }.values())

    def crawl_transaction(self, transaction: Transaction, now: datetime, run_id: str) -> list[Listing]:
        _, subcategory = SECTIONS[transaction]
        seen: set[str] = set()
        seen_pages: dict[str, set[frozenset[str]]] = {}
        partition_filters: dict[str, dict] = {}
        records: list[Listing] = []
        scraped_at = now.isoformat()

        def validate_partition(payload: dict, page_url: str) -> None:
            filters = payload["props"]["pageProps"].get("filterResult", {}).get("filters", {})
            geographic = {key: value["id"] for key, value in filters.items() if key in ("city_id", "district_id", "ward_id")}
            partition = urlsplit(page_url).path
            expected = partition_filters.setdefault(partition, geographic)
            if geographic != expected:
                raise ValueError(f"Muaban.net changed the requested location filters at {page_url}.")

        def build(reference: str, item: dict) -> Listing:
            if not isinstance(item, dict) or (item.get("category_id"), item.get("subcategory_id")) != (33, subcategory):
                raise ValueError("Listing has an unexpected category or transaction.")
            listing_id = str(item.get("id") or "")
            link = urljoin(BASE_URL, clean_text(item.get("url")) or "")
            location = urlsplit(link)
            match = LISTING_ID.search(location.path)
            if (
                listing_id != reference or location.hostname not in HOSTS or location.scheme != "https"
                or not location.path.startswith("/bat-dong-san/") or not match or match[1] != listing_id
            ):
                raise ValueError(f"Muaban.net returned an invalid listing identity or URL for ad {reference}.")
            return build_listing(item, link, transaction, scraped_at, run_id)

        try:
            for page_number, page_url, payload in self.iter_listing_pages(transaction):
                self.check_cancelled()
                if payload is None:
                    self.record_page(transaction)
                    self.checks[transaction].skipped_pages += 1
                    continue
                partition = urlsplit(page_url).path
                partition_pages = seen_pages.setdefault(partition, set())
                for attempt in range(REQUEST_RETRIES + 1):
                    validate_partition(payload, page_url)
                    items = payload["props"]["pageProps"]["classified"]["items"]
                    eligible = [
                        item for item in items if isinstance(item, dict)
                        and (item.get("category_id"), item.get("subcategory_id")) == (33, subcategory)
                    ]
                    if items and not eligible:
                        raise ValueError(f"Muaban.net returned no eligible {transaction} listings at {page_url}.")
                    page_ids = frozenset(str(item.get("id") or "") for item in eligible)
                    if not items or page_ids not in partition_pages:
                        break
                    if attempt == REQUEST_RETRIES:
                        raise ValueError(f"Muaban.net repeated {transaction} page {page_number} after {attempt + 1} loads at {page_url}.")
                    print(f"Retrying repeated Muaban.net {transaction} page {page_number}, attempt {attempt + 2}/3.", file=sys.stderr, flush=True)
                    payload = self.load_listing_page(lambda: self.load_page(page_url, page_number), page_url)
                self.record_page(transaction)
                if not items:
                    continue
                partition_pages.add(page_ids)
                entries = []
                for index, item in enumerate(items):
                    if isinstance(item, dict):
                        if (item.get("category_id"), item.get("subcategory_id")) != (33, subcategory):
                            continue
                        reference = str(item.get("id") or "")
                        if not reference:
                            try:
                                match = LISTING_ID.search(urlsplit(clean_text(item.get("url")) or "").path)
                            except ValueError:
                                match = None
                            reference = match[1] if match else f"unknown-{index}"
                    else:
                        reference = f"unknown-{index}"
                    if reference not in seen:
                        entries.append((reference, item))
                refreshed: dict[int, dict | None] = {}

                def reload(reference: str, attempt: int) -> dict | None:
                    if attempt not in refreshed:
                        refreshed[attempt] = self.load_listing_page(
                            lambda: self.load_page(page_url, page_number), page_url, skip_unavailable=True,
                        )
                    page = refreshed[attempt]
                    if page is None:
                        return None
                    validate_partition(page, page_url)
                    return next((item for item in page["props"]["pageProps"]["classified"]["items"]
                                 if isinstance(item, dict) and str(item.get("id") or "") == reference), None)

                for record in self.iter_listing_records(transaction, entries, build, reload, page_url=page_url):
                    identifier = record["source_listing_id"]
                    if identifier in seen:
                        continue
                    seen.add(identifier)
                    records.append(record)
                    if self.limit is not None and len(records) == self.limit:
                        return records
            self.checks[transaction].pagination_finished = True
        except InterruptedError:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as error:
            cause = error if isinstance(error, (OSError, ValueError)) else ValueError(f"Invalid Muaban.net page data: {error}")
            raise PartialCrawlError(cause, records) from error

        return records


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch Muaban.net listings as a JSON array.")
    parser.add_argument("--transaction", choices=("sale", "rent", "both"), default="both")
    parser.add_argument("--start-page", type=int, default=1, help="First page per transaction type (default: 1).")
    parser.add_argument("--pages", type=int, default=1, help="Pages per transaction type (default: 1).")
    parser.add_argument("--limit", type=int, help="Maximum listings per transaction type within those pages.")
    parser.add_argument("--s3-bucket", help="Upload the JSON to raw/muaban/ in this bucket.")
    args = parser.parse_args()
    try:
        crawler = MuabanCrawler(
            transaction=args.transaction, start_page=args.start_page, pages=args.pages, limit=args.limit,
        )
        if args.s3_bucket:
            load_settings()
        records = crawler.run(bucket=args.s3_bucket, print_json=not args.s3_bucket)
    except (OSError, S3UploadError, ValueError) as error:
        parser.exit(1, f"Muaban.net crawl stopped: {error}\n")

    print(f"Read {len(records)} Muaban.net listings.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
