import json
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from io import BytesIO, TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from src.crawlers.raw_listing import Listing, ListingSummary, RawListing, SellerType


USER_AGENT = "Property-Market-Analytics/1.0"
VIETNAM_TIMEZONE = timezone(timedelta(hours=7))


def fetch_html(url: str, hosts: set[str]) -> bytes:
    request = Request(url, headers={"Accept": "text/html", "User-Agent": USER_AGENT})
    with urlopen(request, timeout=20) as response:
        if urlsplit(response.geturl()).hostname not in hosts:
            raise ValueError(f"Unexpected redirect from {url}.")
        if response.headers.get_content_type() != "text/html":
            raise ValueError(f"Expected an HTML page at {url}.")
        return response.read()


def vietnam_date(value: datetime) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(VIETNAM_TIMEZONE)
    return value.date().isoformat()


def is_negotiable_price(display: str) -> bool:
    label = display.partition("/")[0].strip().casefold()
    return label in {"thỏa thuận", "thoả thuận"}


def summarize_listing(
    record: RawListing, *, seller_name: str | None = None, seller_type: SellerType | None = None,
) -> ListingSummary:
    return cast(ListingSummary, {
        **{key: value for key, value in record.items() if key in ListingSummary.__required_keys__},
        "seller_name": seller_name,
        "seller_type": seller_type,
    })


def serialize_listings(records: Sequence[Listing], *, list_only: bool = False) -> bytes:
    schema = ListingSummary if list_only else RawListing
    if any(record.keys() != schema.__required_keys__ for record in records):
        raise ValueError(f"Listing fields must match {schema.__name__}.")
    output = BytesIO()
    with TextIOWrapper(output, encoding="utf-8", newline="\n") as writer:
        json.dump(records, writer, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        writer.write("\n")
        writer.flush()
        return output.getvalue()


def write_json(content: bytes, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp_dir:
        staged_output = Path(temp_dir) / output.name
        staged_output.write_bytes(content)
        staged_output.replace(output)
