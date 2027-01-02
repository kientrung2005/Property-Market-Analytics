import json
import re
import sys
import unicodedata
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from http.client import IncompleteRead
from io import BytesIO, TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from typing import Literal, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from src.crawlers.raw_listing import Listing, RawListing


USER_AGENT = "Property-Market-Analytics/1.0"
VIETNAM_TIMEZONE = timezone(timedelta(hours=7))
REQUEST_RETRIES = 2
Result = TypeVar("Result")

def fetch_with_retry(
    fetch: Callable[[], Result], url: str, *, wait: Callable[[float], None] = sleep, interval: float = 1,
) -> Result:
    for retry in range(REQUEST_RETRIES + 1):
        delay = interval if retry == 0 else max(interval, 2 ** (retry - 1))
        wait(delay)
        try:
            return fetch()
        except (URLError, TimeoutError, ConnectionError, IncompleteRead, json.JSONDecodeError) as error:
            if retry == REQUEST_RETRIES or (
                isinstance(error, HTTPError) and error.code not in (408, 500, 502, 503, 504)
            ):
                raise
            if isinstance(error, HTTPError):
                error.close()
            print(f"Retrying request {retry + 1}/{REQUEST_RETRIES} at {url}: {error}", file=sys.stderr, flush=True)
    raise RuntimeError(f"Request retries exhausted at {url}.")


def fetch_html(
    url: str, hosts: set[str], *, wait: Callable[[float], None] = sleep, interval: float = 1,
) -> bytes:
    request = Request(url, headers={"Accept": "text/html", "User-Agent": USER_AGENT})

    def read() -> bytes:
        with urlopen(request, timeout=20) as response:
            if urlsplit(response.geturl()).hostname not in hosts:
                raise ValueError(f"Unexpected redirect from {url}.")
            if response.headers.get_content_type() != "text/html":
                raise ValueError(f"Expected an HTML page at {url}.")
            return response.read()

    return fetch_with_retry(read, url, wait=wait, interval=interval)


def vietnam_date(value: datetime) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(VIETNAM_TIMEZONE)
    return value.date().isoformat()


def is_negotiable_price(display: str) -> bool:
    label = display.partition("/")[0].strip().casefold()
    return label in {"thỏa thuận", "thoả thuận"}


def decimal_number(value: str, *, group_thousands: bool = False) -> Decimal:
    if "." in value and "," in value:
        point = "." if value.rfind(".") > value.rfind(",") else ","
        grouping = "," if point == "." else "."
        if not re.fullmatch(rf"\d{{1,3}}(?:{re.escape(grouping)}\d{{3}})+{re.escape(point)}\d+", value):
            raise ValueError("Invalid number separators.")
        value = value.replace(grouping, "").replace(point, ".")
    elif group_thousands or value.count(".") > 1 or value.count(",") > 1:
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+|\d{1,3}(?:,\d{3})+", value):
            value = re.sub(r"[.,]", "", value)
        else:
            value = value.replace(",", ".")
    else:
        value = value.replace(",", ".")
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("Invalid decimal number.") from error
    if not number.is_finite():
        raise ValueError("Expected a finite number.")
    return number


def area_from_display(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"\s*(\d+(?:[.,]\d+)*)\s*m\s*(?:²|2|\^\s*2)\s*", value, re.IGNORECASE)
    if match:
        try:
            number = decimal_number(match[1], group_thousands=True)
            result = float(number)
            if number > 0 and result < float("inf"):
                return result
        except (ValueError, OverflowError):
            pass
    return None


def price_units(display: str) -> list[str]:
    label = unicodedata.normalize("NFC", display).casefold()
    return [re.sub(r"\s+", "", unit).replace("²", "2").replace("^2", "2")
            for unit in label.split("/")[1:]]


def normalize_money_text(value: str) -> str:
    content = unicodedata.normalize("NFC", value).casefold().replace("\u00a0", " ")
    content = re.sub(r"(?<=\d)\s*(?:tỷ|tỉ|ty)\s*[đd](?:ồng)?(?=\W|$)", " tỷ", content)
    content = re.sub(r"(?<=\d)\s*(?:tỉ|ty)(?=\W|\d|$)", " tỷ", content)
    content = re.sub(r"(?<=\d)\s*tr(?=\W|\d|$)", " triệu", content)
    content = re.sub(r"\b(tỷ|tỉ|triệu|nghìn|ngàn)\s*đ(?:ồng)?(?=\W|$)", r"\1", content)
    content = re.sub(r"(?<=[^\d]),(?=\d)", ", ", content)
    return re.sub(
        r"(?<![\w.,])(\d+)[ \t]*(tỷ|triệu)[ \t]*(\d{1,3})(?=\W|$)"
        r"(?![.,\w]|[ \t]*(?:tỷ|triệu|nghìn|ngàn|m2|m²|ha|phòng|pn|wc|tầng|lầu|tháng|năm|ngày|tuần|mặt|hầm|chỗ)\b)",
        r"\1.\3 \2", content,
    )


def total_listing_price(
    display: str, transaction: str, *, area: object = None, total_price: int | None = None,
) -> int | Literal["Thỏa thuận"] | None:
    label = normalize_money_text(display).strip()
    if is_negotiable_price(label):
        return "Thỏa thuận"
    parts = label.split("/")
    units = price_units(label)
    per_sqm = units == ["m2"] if transaction == "sale" else units in (
        ["m2", "tháng"], ["m2", "1tháng"], ["tháng", "m2"], ["1tháng", "m2"],
    )
    if transaction not in ("sale", "rent") or (units and not per_sqm
        and not (transaction == "rent" and units in (["tháng"], ["1tháng"]))):
        return None
    amount = parts[0].strip()
    currencies = {"tỷ": 10**9, "tỉ": 10**9, "triệu": 10**6, "nghìn": 1000,
                  "ngàn": 1000, "đồng": 1, "vnd": 1, "đ": 1}
    pattern = r"(\d+(?:[.,]\d+)*)\s*(" + "|".join(currencies) + r")\b"
    matches = re.findall(pattern, amount)
    if not matches or re.sub(pattern, "", amount).strip():
        return None
    value = Decimal(0)
    grouped_value = Decimal(0)
    precision = None
    for number, currency in matches:
        try:
            amount_value = decimal_number(number, group_thousands=currencies[currency] == 1)
            value += amount_value * currencies[currency]
            grouped_value += decimal_number(number, group_thousands=True) * currencies[currency]
            step = Decimal(currencies[currency]) * Decimal(10) ** amount_value.as_tuple().exponent
            precision = min(precision, step) if precision is not None else step
        except (ValueError, InvalidOperation):
            return None
    if per_sqm:
        if isinstance(area, bool) or not isinstance(area, (int, float, Decimal)):
            return None
        size = Decimal(str(area))
        if not size.is_finite() or size <= 0:
            return None
        value = (value * size).to_integral_value(rounding=ROUND_HALF_UP)
    elif type(total_price) is int and total_price > 0 and precision is not None:
        if grouped_value != value and grouped_value == total_price:
            return total_price
        precise_value = Decimal(total_price) / precision
        # Sources can either round or truncate the displayed amount.
        if any(precise_value.to_integral_value(rounding=mode) == value / precision
               for mode in (ROUND_HALF_UP, ROUND_DOWN)):
            return total_price
    return int(value) if value.is_finite() and value > 0 and value == value.to_integral_value() else None




def serialize_listings(records: Sequence[Listing]) -> bytes:
    schema = RawListing
    if any(record.keys() != schema.__required_keys__ for record in records):
        raise ValueError(f"Listing fields must match {schema.__name__}.")
    output = BytesIO()
    with TextIOWrapper(output, encoding="utf-8", newline="\n") as writer:
        json.dump(records, writer, ensure_ascii=False, indent=2, allow_nan=False)
        writer.write("\n")
        writer.flush()
        return output.getvalue()


def write_json(content: bytes, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp_dir:
        staged_output = Path(temp_dir) / output.name
        staged_output.write_bytes(content)
        staged_output.replace(output)
