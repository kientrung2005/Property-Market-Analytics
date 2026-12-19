import argparse
import json
import re
import sys
from collections.abc import Callable, Iterator
from datetime import datetime
from decimal import Decimal
from itertools import count, islice
from math import isfinite
from pathlib import Path
from time import sleep
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from configs.settings import load_settings
from src.crawlers.base_crawler import BaseCrawler
from src.crawlers.raw_listing import CrawlTransaction, Listing, ListingSummary, RawListing, Transaction
from src.storage.s3_client import S3UploadError
from src.utils.listing_utils import VIETNAM_TIMEZONE, fetch_html, is_negotiable_price, vietnam_date


BASE_URL = "https://bds123.vn"
HOSTS = {"bds123.vn", "www.bds123.vn"}
SECTIONS: dict[Transaction, str] = {"sale": "/mua-ban-nha-dat.html", "rent": "/cho-thue-nha-dat.html"}
LISTING_ID = re.compile(r"-pr(\d+)\.html$")
NUMBER = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d+(?:[.,]\d+)?)"
AREA = re.compile(rf"^({NUMBER})\s*m[²2]", re.IGNORECASE)
PRICE_UNITS = {"tỷ": 10**9, "tỉ": 10**9, "triệu": 10**6, "nghìn": 1000, "ngàn": 1000, "đồng": 1, "đ": 1}
PRICE_AMOUNT = re.compile(rf"({NUMBER})\s*({'|'.join(PRICE_UNITS)})\b")
DATE_TIME = re.compile(r"(?:(\d{1,2}:\d{2})\s+)?(\d{1,2}/\d{1,2}/\d{4})")
PROPERTY_TYPES = {
    "apartment": ("căn hộ", "chung cư", "condotel"),
    "house": ("nhà riêng", "nhà nguyên căn", "nhà mặt tiền", "nhà mặt phố", "biệt thự", "nhà phố"),
    "room": ("phòng trọ", "nhà trọ", "ở ghép"),
    "land": ("đất", "trang trại"),
    "commercial": ("văn phòng", "mặt bằng", "kho", "nhà xưởng", "cửa hàng", "kiot", "nhà hàng", "khách sạn"),
}
OFFER_TYPES = {"Apartment": "apartment", "SingleFamilyResidence": "house", "House": "house", "Room": "room"}


def fetch_page(url: str, wait: Callable[[float], None] = sleep) -> BeautifulSoup:
    for attempt in range(2):
        wait(2.5)
        try:
            return BeautifulSoup(fetch_html(url, HOSTS), "html.parser")
        except URLError as error:
            if attempt or (isinstance(error, HTTPError) and error.code not in (502, 504)):
                raise
        except TimeoutError:
            if attempt:
                raise
    raise ValueError(f"Could not read {url}.")


def text(tag: Tag | None) -> str | None:
    return (tag.get_text(" ", strip=True) or None) if tag else None


def detail_fields(page: BeautifulSoup) -> dict[str, str]:
    return {
        label: value
        for term in page.select("main dt, section.box dt")
        if (label := text(term)) and (value := text(term.find_next_sibling("dd")))
    }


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


def listing_price(page: BeautifulSoup, transaction: Transaction) -> int | Literal["Thỏa thuận"] | None:
    label = page.find("span", string="Giá bán" if transaction == "sale" else "Giá thuê")
    display = (text(label.find_next_sibling("span")) or "") if label else ""
    structured_price = next((
        price for entity in schema_entities(page, "RealEstateListing") if (price := offer_price(entity.get("offers")))
    ), None)
    return price_from_display(display, transaction, structured_price)


def listing_datetime(value: str | None) -> datetime | None:
    match = DATE_TIME.search(value or "")
    if match:
        try:
            return datetime.strptime(f"{match[1] or '00:00'} {match[2]}", "%H:%M %d/%m/%Y").replace(tzinfo=VIETNAM_TIMEZONE)
        except ValueError:
            pass
    return None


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
) -> ListingSummary:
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

    return {
        "source": "bds123",
        "source_listing_id": identifier,
        "listing_url": url,
        "title": title,
        "description": offer.get("description") or text(card.select_one(".post-content > p")),
        "transaction_type": transaction,
        "property_type": property_type or OFFER_TYPES.get(property_data.get("@type"), "other"),
        "price": price,
        "area": area,
        "bedrooms": room_count(str(property_data.get("numberOfBedrooms"))),
        "province": location.get("addressRegion") or (places[-1] if len(places) >= 2 else None),
        "district": location.get("addressLocality") or next((part for part in places[:-1] if part.startswith(("Quận ", "Huyện ", "Thị xã "))), None),
        "ward": next((part for part in places if part.startswith(("Phường ", "Xã ", "Thị trấn ", "Đặc khu "))), None),
        "address": address,
        "published_date": published_date,
        "seller_name": text(card.select_one(".post-content .flex-grow-1.lh-1 .text-body.fw-medium.line-row-1")),
        "seller_type": None,
        "scraped_at": scraped_at,
        "crawl_run_id": run_id,
    }


def build_listing(
    page: BeautifulSoup, url: str, identifier: str, transaction: Transaction, now: datetime, run_id: str,
) -> RawListing:
    fields = detail_fields(page)
    title = text(page.select_one("h1"))
    if not title or fields.get("Mã tin") != identifier:
        raise ValueError(f"BDS123 did not return the requested listing {identifier}.")

    category = fields.get("Loại hình nhà ở") or fields.get("Loại hình bất động sản") or fields.get("Loại hình đất")
    label = (category or "").casefold().removeprefix("bán ").removeprefix("cho thuê ")
    property_type = next((group for group, labels in PROPERTY_TYPES.items() if label.startswith(labels)), "other")
    description = page.select_one("#scrollspySection_Mota > div")
    address = text(page.select_one("#scrollspySection_Bando > p"))
    if address:
        address = address.removesuffix("Xem bản đồ lớn").strip() or None
    places = [part.strip() for part in address.split(",") if part.strip()] if address else []
    province = places[-1] if len(places) >= 2 else None
    area_value = fields.get("Diện tích")
    if not area_value and (area_label := page.find("span", string="Diện tích")):
        area_value = text(area_label.find_next_sibling("span"))
    area = AREA.match(area_value or "")
    published = listing_datetime(fields.get("Ngày đăng"))
    expires = listing_datetime(fields.get("Ngày hết hạn"))

    return {
        "source": "bds123",
        "source_listing_id": identifier,
        "listing_url": url,
        "title": title,
        "description": (description.get_text("\n", strip=True) or None) if description else None,
        "category": category,
        "transaction_type": transaction,
        "property_type": property_type,
        "price": listing_price(page, transaction),
        "area": float(number(area[1])) if area else None,
        "bedrooms": room_count(fields.get("Số phòng ngủ")),
        "bathrooms": room_count(fields.get("Số phòng vệ sinh")),
        "direction": fields.get("Hướng chính"),
        "legal_status": fields.get("Giấy tờ pháp lý"),
        "furnishing": fields.get("Tình trạng nội thất"),
        "project_name": fields.get("Dự án") or fields.get("Tên dự án"),
        "province": province,
        "district": next((place for place in places[:-1] if place.startswith(("Quận ", "Huyện ", "Thị xã "))), None),
        "ward": next((place for place in places if place.startswith(("Phường ", "Xã ", "Thị trấn ", "Đặc khu "))), None),
        "street": next((place for place in places if re.match(r"^(?:\d[^\s]*\s+)?(?:Đường|Phố|Hẻm|Ngõ)\s", place)), None),
        "address": address,
        "published_date": published.date().isoformat() if published else None,
        "listing_status": ("expired" if expires <= now else "active") if expires else None,
        "scraped_at": now.isoformat(),
        "crawl_run_id": run_id,
    }


class Bds123Crawler(BaseCrawler):
    source = "bds123"
    name = "BDS123"

    def __init__(
        self, *, transaction: CrawlTransaction = "both", start_page: int = 1, pages: int | None = 1,
        limit: int | None = None, detail_workers: int = 1, list_only: bool = False,
    ) -> None:
        super().__init__(transaction, detail_workers, list_only=list_only)
        if start_page < 1 or (pages is not None and pages < 1) or (limit is not None and limit < 1):
            raise ValueError("--start-page, --pages and --limit must be positive.")
        self.start_page = start_page
        self.pages = pages
        self.limit = limit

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

        def load_listing(candidate: tuple[str, str]) -> RawListing | None:
            identifier, url = candidate
            try:
                detail = fetch_page(url, self.wait_before_request)
            except HTTPError as error:
                if error.code not in (404, 410):
                    raise
                print(f"Listing {identifier} is no longer available.", file=sys.stderr)
                return None
            return build_listing(detail, url, identifier, transaction, now, run_id)

        page_numbers = count(self.start_page) if self.pages is None else range(self.start_page, self.start_page + self.pages)
        for page_number in page_numbers:
            self.check_cancelled()
            print(f"Reading BDS123 {transaction} page {page_number}.", file=sys.stderr, flush=True)
            page_url = BASE_URL + section + (f"?page={page_number}" if page_number > 1 else "")
            page = fetch_page(page_url, self.wait_before_request)
            heading = text(page.select_one("h2.box-title")) or ""
            expected = "tin bán nhà đất" if transaction == "sale" else "tin cho thuê nhà đất"
            if expected not in heading.casefold():
                raise ValueError(f"BDS123 returned an unexpected listing page at {page_url}.")

            links: dict[str, tuple[str, Tag]] = {}
            for item in page.select("article.post-listing h3.post-title > a[href]"):
                url = urljoin(BASE_URL, item["href"])
                parts = urlsplit(url)
                if parts.scheme == "https" and parts.hostname in HOSTS and (match := LISTING_ID.search(parts.path)):
                    links[match[1]] = (url, item.find_parent("article"))
            new_ids = links.keys() - seen
            if not links and re.match(r"^0\s+tin\b", heading):
                break
            if not new_ids:
                raise ValueError(f"BDS123 page {page_number} returned no new {transaction} listings.")

            remaining = self.limit - len(records) if self.limit is not None else None
            if self.list_only:
                metadata = list_metadata(page)
                records.extend(islice((
                    build_list_record(card, url, identifier, transaction, scraped_at, run_id, metadata.get(identifier, {}))
                    for identifier, (url, card) in links.items() if identifier in new_ids
                ), remaining))
            else:
                candidates = ((identifier, url) for identifier, (url, _) in links.items() if identifier in new_ids)
                records.extend(self.iter_parallel(candidates, load_listing, remaining))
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
                break
        return records


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch nationwide BDS123 listings as a JSON array.")
    parser.add_argument("--transaction", choices=("sale", "rent", "both"), default="both")
    parser.add_argument("--start-page", type=int, default=1, help="First page per transaction type.")
    parser.add_argument("--pages", type=int, default=1, help="Maximum pages per transaction type.")
    parser.add_argument("--limit", type=int, help="Maximum listings per transaction type within those pages.")
    parser.add_argument("--s3-bucket", help="Override S3_BUCKET in .env.")
    parser.add_argument("--list-only", action="store_true", help="Collect fields from listing pages without fetching details.")
    parser.add_argument("--dry-run", action="store_true", help="Print JSON without uploading to S3.")
    args = parser.parse_args()
    settings = None if args.dry_run else load_settings()
    bucket = (args.s3_bucket or settings.s3_bucket) if settings else None
    if not bucket and not args.dry_run:
        parser.error("Set S3_BUCKET in .env, pass --s3-bucket, or use --dry-run.")

    try:
        crawler = Bds123Crawler(
            transaction=args.transaction, start_page=args.start_page, pages=args.pages, limit=args.limit,
            list_only=args.list_only,
        )
        records = crawler.run(bucket=bucket, print_json=args.dry_run)
    except (OSError, S3UploadError, ValueError) as error:
        parser.exit(1, f"BDS123 crawl stopped: {error}\n")

    print(f"Read {len(records)} BDS123 listings.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
