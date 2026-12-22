import argparse
import json
import re
import sys
from collections.abc import Callable, Iterator
from datetime import datetime
from decimal import Decimal
from itertools import count, islice
from math import ceil, isfinite
from pathlib import Path
from time import sleep
from typing import Literal
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from configs.settings import load_settings
from src.crawlers.base_crawler import BaseCrawler
from src.crawlers.raw_listing import CrawlTransaction, Listing, RawListing, Transaction
from src.storage.s3_client import S3UploadError
from src.utils.listing_utils import fetch_html, is_negotiable_price, vietnam_date
from src.utils.location_utils import normalize_province


BASE_URL = "https://bds123.vn"
HOSTS = {"bds123.vn", "www.bds123.vn"}
LISTINGS_PER_PAGE = 20
SECTIONS: dict[Transaction, str] = {"sale": "/mua-ban-nha-dat.html", "rent": "/cho-thue-nha-dat.html"}
LISTING_ID = re.compile(r"-pr(\d+)\.html$")
NUMBER = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d+(?:[.,]\d+)?)"
AREA = re.compile(rf"^({NUMBER})\s*m[²2]", re.IGNORECASE)
PRICE_UNITS = {"tỷ": 10**9, "tỉ": 10**9, "triệu": 10**6, "nghìn": 1000, "ngàn": 1000, "đồng": 1, "đ": 1}
PRICE_AMOUNT = re.compile(rf"({NUMBER})\s*({'|'.join(PRICE_UNITS)})\b")
PROPERTY_TYPES = {
    "apartment": ("căn hộ", "chung cư", "condotel"),
    "house": ("nhà riêng", "nhà nguyên căn", "nhà mặt tiền", "nhà mặt phố", "biệt thự", "nhà phố"),
    "room": ("phòng trọ", "nhà trọ", "ở ghép"),
    "land": ("đất", "trang trại"),
    "commercial": ("văn phòng", "mặt bằng", "kho", "nhà xưởng", "cửa hàng", "kiot", "nhà hàng", "khách sạn"),
}
OFFER_TYPES = {"Apartment": "apartment", "SingleFamilyResidence": "house", "House": "house", "Room": "room"}


def fetch_page(url: str, wait: Callable[[float], None] = sleep, *, interval: float = 1) -> BeautifulSoup:
    return BeautifulSoup(fetch_html(url, HOSTS, wait=wait, interval=interval), "html.parser")


def text(tag: Tag | None) -> str | None:
    return (tag.get_text(" ", strip=True) or None) if tag else None


def number(value: str, *, group_thousands: bool = False) -> Decimal:
    if "." in value and "," in value:
        decimal_point = "." if value.rfind(".") > value.rfind(",") else ","
        grouping = "," if decimal_point == "." else "."
        return Decimal(value.replace(grouping, "").replace(decimal_point, "."))
    if group_thousands or value.count(".") > 1 or value.count(",") > 1:
        if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", value):
            return Decimal(re.sub(r"[.,]", "", value))
    return Decimal(value.replace(",", "."))


def schema_entities(page: BeautifulSoup, schema_type: str) -> Iterator[dict]:
    for script in page.select('script[type="application/ld+json"]'):
        try:
            entity = json.loads(script.get_text())
        except ValueError:
            continue
        if isinstance(entity, dict) and entity.get("@type") == schema_type:
            yield entity


def offer_price(offer: dict | None) -> int | None:
    if isinstance(offer, dict) and offer.get("priceCurrency") == "VND":
        value = str(offer.get("price"))
        if re.fullmatch(r"[1-9][0-9]*", value):
            return int(value)
    return None


def price_from_display(
    display: str, transaction: Transaction, structured_price: int | None = None,
) -> int | Literal["Thỏa thuận"] | None:
    if is_negotiable_price(display):
        return "Thỏa thuận"
    amount, _, unit = display.casefold().partition("/")
    amount = amount.strip()
    if unit and (transaction == "sale" or not re.fullmatch(r"\s*(?:1\s*)?tháng\s*", unit)):
        return None
    parts = PRICE_AMOUNT.findall(amount)
    if not parts or PRICE_AMOUNT.sub("", amount).strip():
        return None
    if structured_price is not None:
        return structured_price
    total = sum(
        number(value, group_thousands=PRICE_UNITS[currency] == 1) * PRICE_UNITS[currency]
        for value, currency in parts
    )
    return int(total) if total > 0 and total == int(total) else None


def room_count(value: str | None) -> int | None:
    match = re.match(r"^(\d+)\b", value or "")
    return int(match[1]) if match else None


def list_metadata(page: BeautifulSoup) -> dict[str, dict]:
    listings: dict[str, dict] = {}
    for collection in schema_entities(page, "CollectionPage"):
        main = collection.get("mainEntity")
        items = main.get("itemListElement") if isinstance(main, dict) else None
        for entry in items if isinstance(items, list) else ():
            item = entry.get("item") if isinstance(entry, dict) else None
            offer = item.get("offers") if isinstance(item, dict) else None
            link = offer.get("url") if isinstance(offer, dict) else None
            if isinstance(link, str):
                url = urlsplit(urljoin(BASE_URL, link))
                if url.hostname in HOSTS and (match := LISTING_ID.search(url.path)):
                    listings[match[1]] = item
    return listings


def build_list_record(
    card: Tag, url: str, identifier: str, transaction: Transaction, scraped_at: str, run_id: str, metadata: dict,
) -> RawListing:
    offer = metadata.get("offers") or {}
    property_data = offer.get("itemOffered")
    property_data = property_data if isinstance(property_data, dict) else {}
    location = property_data.get("address")
    location = location if isinstance(location, dict) else {}
    stats = card.select_one(".post-content > div.mt-2, .post-content > div.hstack") or card
    address = location.get("streetAddress") or text(card.select_one(".post-content > div.mt-2 span.line-row-1"))
    places = [part.strip() for part in address.split(",") if part.strip()] if isinstance(address, str) else []
    title = offer.get("name") or text(card.select_one("h3.post-title"))
    label = (title or "").casefold().removeprefix("chính chủ ").removeprefix("cần ")
    label = label.removeprefix("bán ").removeprefix("cho thuê ")
    property_type = next((group for group, labels in PROPERTY_TYPES.items() if label.startswith(labels)), None)
    floor = property_data.get("floorSize") or {}
    area = floor.get("value") if isinstance(floor, dict) and floor.get("unitText") in ("m²", "m2") else None
    if type(area) not in (int, float) or not isfinite(area) or area <= 0:
        match = next((match for span in stats.select("span") if (match := AREA.match(text(span) or ""))), None)
        area = float(number(match[1])) if match else None
    published_date = None
    if isinstance(posted := metadata.get("datePosted"), str):
        try:
            published_date = vietnam_date(datetime.fromisoformat(posted))
        except ValueError:
            pass
    display = text(stats.select_one("span.text-emerald")) or ""
    price = price_from_display(display, transaction, offer_price(offer))
    description = offer.get("description") or text(card.select_one(".post-content > p"))

    return {
        "source": "bds123",
        "source_listing_id": identifier,
        "listing_url": url,
        "title": title,
        "description": description,
        "transaction_type": transaction,
        "property_type": property_type or OFFER_TYPES.get(property_data.get("@type"), "other"),
        "price": price,
        "area": area,
        "bedrooms": room_count(str(property_data.get("numberOfBedrooms"))),
        "province": normalize_province(location.get("addressRegion")) or normalize_province(places[-1] if len(places) >= 2 else None),
        "district": location.get("addressLocality") or next((part for part in places[:-1] if part.startswith(("Quận ", "Huyện ", "Thị xã "))), None),
        "ward": next((part for part in places if part.startswith(("Phường ", "Xã ", "Thị trấn ", "Đặc khu "))), None),
        "address": address,
        "published_date": published_date,
        "scraped_at": scraped_at,
        "crawl_run_id": run_id,
    }


class Bds123Crawler(BaseCrawler):
    source = "bds123"
    name = "BDS123"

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

    def iter_listing_pages(self, transaction: Transaction) -> Iterator[tuple[int, BeautifulSoup]]:
        section = SECTIONS[transaction]

        def load_page(number: int) -> tuple[int, BeautifulSoup]:
            self.check_cancelled()
            print(f"Reading BDS123 {transaction} page {number}.", file=sys.stderr, flush=True)
            url = BASE_URL + section + (f"?page={number}" if number > 1 else "")
            return number, fetch_page(url, self.wait_before_request, interval=1)

        first_number, first_page = load_page(self.start_page)
        heading = text(first_page.select_one("h2.box-title")) or ""
        total_match = re.match(r"^([\d.,]+)\s+tin\b", heading)
        total = int(re.sub(r"[.,]", "", total_match[1])) if total_match else None
        yield first_number, first_page
        del first_page

        end_page = self.start_page + self.pages - 1 if self.pages is not None else None
        if total is not None:
            last_page = max(self.start_page, ceil(total / LISTINGS_PER_PAGE))
            end_page = min(end_page, last_page) if end_page is not None else last_page
        numbers = count(self.start_page + 1) if end_page is None else range(self.start_page + 1, end_page + 1)
        if self.workers > 1 and total is not None:
            yield from self.iter_parallel(numbers, load_page)
        else:
            for number in numbers:
                yield load_page(number)

    def crawl(self, now: datetime, run_id: str) -> list[Listing]:
        return list({
            record["source_listing_id"]: record
            for group in self.iter_transactions(lambda transaction: self.crawl_transaction(transaction, now, run_id))
            for record in group
        }.values())

    def crawl_transaction(self, transaction: Transaction, now: datetime, run_id: str) -> list[Listing]:
        section = SECTIONS[transaction]
        records: list[Listing] = []
        seen: set[str] = set()
        scraped_at = now.isoformat()

        for page_number, page in self.iter_listing_pages(transaction):
            self.check_cancelled()
            page_url = BASE_URL + section + (f"?page={page_number}" if page_number > 1 else "")
            heading = text(page.select_one("h2.box-title")) or ""
            expected = "tin bán nhà đất" if transaction == "sale" else "tin cho thuê nhà đất"
            if expected not in heading.casefold():
                raise ValueError(f"BDS123 returned an unexpected listing page at {page_url}.")
            total_match = re.match(r"^([\d.,]+)\s+tin\b", heading)
            total = int(re.sub(r"[.,]", "", total_match[1])) if total_match else None
            self.record_page(transaction, empty=page_number == self.start_page and total == 0)

            links: dict[str, tuple[str, Tag]] = {}
            for item in page.select("article.post-listing h3.post-title > a[href]"):
                url = urljoin(BASE_URL, item["href"])
                parts = urlsplit(url)
                if parts.scheme == "https" and parts.hostname in HOSTS and (match := LISTING_ID.search(parts.path)):
                    links[match[1]] = (url, item.find_parent("article"))
            new_ids = links.keys() - seen
            if not links and re.match(r"^0\s+tin\b", heading):
                self.checks[transaction].pagination_finished = True
                break
            if not new_ids:
                raise ValueError(f"BDS123 page {page_number} returned no new {transaction} listings.")

            remaining = self.limit - len(records) if self.limit is not None else None
            metadata = list_metadata(page)
            records.extend(islice((
                build_list_record(card, url, identifier, transaction, scraped_at, run_id, metadata.get(identifier, {}))
                for identifier, (url, card) in links.items() if identifier in new_ids
            ), remaining))
            if self.limit is not None and len(records) == self.limit:
                return records
            seen.update(links)

            next_page = False
            for link in page.select("a.page-link[href]"):
                target = urlsplit(urljoin(page_url, link["href"]))
                if target.path == section and parse_qs(target.query).get("page") == [str(page_number + 1)]:
                    next_page = True
                    break
            if not next_page:
                self.checks[transaction].pagination_finished = True
                break
        return records


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch nationwide BDS123 listings as a JSON array.")
    parser.add_argument("--transaction", choices=("sale", "rent", "both"), default="both")
    parser.add_argument("--start-page", type=int, default=1, help="First page per transaction type.")
    parser.add_argument("--pages", type=int, default=1, help="Maximum pages per transaction type.")
    parser.add_argument("--limit", type=int, help="Maximum listings per transaction type within those pages.")
    parser.add_argument("--s3-bucket", help="Override S3_BUCKET in .env.")
    parser.add_argument("--dry-run", action="store_true", help="Print JSON without uploading to S3.")
    args = parser.parse_args()
    settings = None if args.dry_run else load_settings()
    bucket = (args.s3_bucket or settings.s3_bucket) if settings else None
    if not bucket and not args.dry_run:
        parser.error("Set S3_BUCKET in .env, pass --s3-bucket, or use --dry-run.")

    try:
        crawler = Bds123Crawler(
            transaction=args.transaction, start_page=args.start_page, pages=args.pages, limit=args.limit,
        )
        records = crawler.run(bucket=bucket, print_json=args.dry_run)
    except (OSError, S3UploadError, ValueError) as error:
        parser.exit(1, f"BDS123 crawl stopped: {error}\n")

    print(f"Read {len(records)} BDS123 listings.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
