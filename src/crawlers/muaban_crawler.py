import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from time import sleep
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from configs.settings import load_settings
from src.crawlers.base_crawler import BaseCrawler
from src.crawlers.raw_listing import CrawlTransaction, RawListing, Transaction
from src.storage.s3_client import S3UploadError
from src.utils.listing_utils import fetch_html, is_negotiable_price, vietnam_date


BASE_URL = "https://muaban.net"
HOSTS = {"muaban.net", "www.muaban.net"}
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
AREA = re.compile(r"^([0-9]+(?:[.,][0-9]+)*)\s*m[²2](?:\s|$)", re.IGNORECASE)
MONTHLY_PRICE = re.compile(r"/\s*(?:1\s*)?tháng\s*$", re.IGNORECASE)


def fetch_payload(url: str) -> dict:
    sleep(2.3)
    try:
        page = BeautifulSoup(fetch_html(url, HOSTS), "html.parser")
    except HTTPError as error:
        if error.code == 429:
            retry_after = error.headers.get("Retry-After")
            hint = f" Retry-After: {retry_after}." if retry_after else ""
            raise ValueError(f"Muaban.net returned HTTP 429 at {url}.{hint}") from error
        raise

    script = page.select_one("script#__NEXT_DATA__")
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


def listing_price(entry: dict, transaction: Transaction) -> int | Literal["Thỏa thuận"] | None:
    price = entry.get("price")
    display = clean_text(entry.get("price_display")) or ""
    if is_negotiable_price(display):
        return "Thỏa thuận"
    if type(price) is not int or price <= 0 or not display:
        return None
    if transaction == "rent":
        return price if display.count("/") == 1 and MONTHLY_PRICE.search(display) else None
    return price if "/" not in display else None


def listing_area(attributes: list[str], fields: dict[str, str]) -> float | None:
    for value in [*attributes, fields.get("Diện tích đất", ""), fields.get("Diện tích sử dụng", "")]:
        match = AREA.match(value)
        if match:
            number = match[1]
            if "," in number:
                number = number.replace(".", "").replace(",", ".")
            elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", number):
                number = number.replace(".", "")
            try:
                return float(number)
            except ValueError:
                continue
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
    location = clean_text(entry.get("location")) or ""
    names = [part.strip() for part in location.split(",")]
    section = SECTIONS[transaction][0]
    links = [
        crumb for crumb in entry.get("breadcrumbs") or []
        if isinstance(crumb, dict) and (clean_text(crumb.get("url")) or "").startswith(section + "-")
    ]
    province = clean_text(links[0].get("name")) if links else None
    names.extend(name for crumb in links[1:] if (name := clean_text(crumb.get("name"))))
    district = next((name for name in names if name != province and name.startswith(("Quận ", "Huyện ", "Thị xã ", "TP. ", "Thành phố "))), None)
    ward = next((name for name in names if name.startswith(("Phường ", "Xã ", "Thị trấn ", "Đặc khu "))), None)
    return province, district, ward


def publication_date(value: object) -> str | None:
    if isinstance(value, str) and value:
        try:
            return vietnam_date(datetime.fromisoformat(value))
        except ValueError:
            pass
    return None


def image_urls(entry: dict) -> list[str] | None:
    images = [image.get("url") for image in entry.get("images") or [] if isinstance(image, dict)]
    urls = [url for url in images if isinstance(url, str) and url.startswith("https://")]
    if not urls:
        urls = [url for url in entry.get("covers") or [] if isinstance(url, str) and url.startswith("https://")]
    return list(dict.fromkeys(urls)) or None


def build_listing(
    entry: dict, item: dict, url: str, transaction: Transaction, scraped_at: str, run_id: str,
) -> RawListing:
    fields = parameters(entry)
    attributes = [
        value for attribute in entry.get("attributes") or []
        if isinstance(attribute, dict) and (value := clean_text(attribute.get("value")))
    ]
    category = (
        fields.get("Loại hình bất động sản") or fields.get("Loại hình căn hộ")
        or fields.get("Loại hình nhà ở") or fields.get("Loại hình đất") or clean_text(item.get("category_name"))
    )
    province, district, ward = admin_areas(entry, transaction)
    body = clean_text(entry.get("body"))
    description = BeautifulSoup(body, "html.parser").get_text("\n", strip=True) if body else None

    return {
        "source": "muaban",
        "source_listing_id": str(entry["id"]),
        "listing_url": url,
        "title": clean_text(entry.get("title")),
        "description": description or None,
        "category": category,
        "transaction_type": transaction,
        "property_type": property_type(entry, category),
        "price": listing_price(entry, transaction),
        "area": listing_area(attributes, fields),
        "bedrooms": room_count(fields.get("Số phòng ngủ"), attributes, "PN"),
        "bathrooms": room_count(fields.get("Số phòng vệ sinh"), attributes, "WC"),
        "direction": fields.get("Hướng cửa chính"),
        "legal_status": fields.get("Giấy tờ pháp lý"),
        "furnishing": fields.get("Tình trạng nội thất") or fields.get("Nội thất"),
        "project_name": fields.get("Dự án"),
        "province": province,
        "district": district,
        "ward": ward,
        "street": fields.get("Đường/Phố") or fields.get("Đường"),
        "address": clean_text(entry.get("address")) or clean_text(entry.get("merge_address")) or clean_text(entry.get("location")),
        "published_date": publication_date(entry.get("publish_at")),
        "listing_status": "active" if entry.get("publish") is True else None,
        "image_urls": image_urls(entry),
        "scraped_at": scraped_at,
        "crawl_run_id": run_id,
    }


class MuabanCrawler(BaseCrawler):
    source = "muaban"
    name = "Muaban.net"

    def __init__(
        self, *, transaction: CrawlTransaction = "both", start_page: int = 1, pages: int = 1, limit: int | None = None,
    ) -> None:
        super().__init__(transaction)
        if min(start_page, pages) < 1 or (limit is not None and limit < 1):
            raise ValueError("--start-page, --pages and --limit must be positive.")
        self.start_page = start_page
        self.pages = pages
        self.limit = limit

    def crawl(self, now: datetime, run_id: str) -> list[RawListing]:
        return list({
            record["source_listing_id"]: record
            for transaction in self.transactions
            for record in self.crawl_transaction(transaction, now, run_id)
        }.values())

    def crawl_transaction(self, transaction: Transaction, now: datetime, run_id: str) -> list[RawListing]:
        section, subcategory = SECTIONS[transaction]
        seen: set[str] = set()
        records: list[RawListing] = []

        for page_number in range(self.start_page, self.start_page + self.pages):
            print(f"Reading Muaban.net {transaction} page {page_number}.", file=sys.stderr, flush=True)
            url = BASE_URL + section + (f"?page={page_number}" if page_number > 1 else "")
            payload = fetch_payload(url)
            if str(payload.get("query", {}).get("page") or 1) != str(page_number):
                raise ValueError(f"Muaban.net returned the wrong page for {url}.")
            group = payload["props"]["pageProps"].get("classified")
            if not isinstance(group, dict) or not isinstance(items := group.get("items"), list):
                raise ValueError(f"Muaban.net returned no listing array at {url}.")
            if not items:
                break

            new_ids = 0
            for item in items:
                if not isinstance(item, dict) or (item.get("category_id"), item.get("subcategory_id")) != (33, subcategory):
                    continue
                listing_id = str(item.get("id") or "")
                link = urljoin(BASE_URL, clean_text(item.get("url")) or "")
                location = urlsplit(link)
                match = LISTING_ID.search(location.path)
                if (
                    location.hostname not in HOSTS or location.scheme != "https"
                    or not location.path.startswith("/bat-dong-san/") or not match or match[1] != listing_id
                ):
                    raise ValueError(f"Muaban.net returned an invalid listing URL for ad {listing_id}.")
                if listing_id in seen:
                    continue
                seen.add(listing_id)
                new_ids += 1

                try:
                    detail = fetch_payload(link)["props"]["pageProps"].get("classified")
                except HTTPError as error:
                    if error.code not in (404, 410):
                        raise
                    print(f"Listing {listing_id} is no longer available.", file=sys.stderr)
                    continue
                if not isinstance(detail, dict) or str(detail.get("id")) != listing_id:
                    raise ValueError(f"Muaban.net did not return the requested listing {listing_id}.")
                if detail.get("is_expired") is True or detail.get("publish") is False or detail.get("subcategory_id") != subcategory:
                    continue
                records.append(build_listing(detail, item, link, transaction, now.isoformat(), run_id))
                if self.limit is not None and len(records) == self.limit:
                    return records
            if not new_ids:
                raise ValueError(f"Page {page_number} returned no new {transaction} listing IDs at {url}.")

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
