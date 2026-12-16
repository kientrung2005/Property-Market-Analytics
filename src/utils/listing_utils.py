import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from src.crawlers.raw_listing import RawListing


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


def serialize_listings(records: list[RawListing]) -> bytes:
    if any(record.keys() != RawListing.__required_keys__ for record in records):
        raise ValueError("Raw listing fields must match RawListing.")
    document = json.dumps(records, ensure_ascii=False, indent=2, allow_nan=False)
    return (document + "\n").encode("utf-8")


def write_json(content: bytes, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp_dir:
        staged_output = Path(temp_dir) / output.name
        staged_output.write_bytes(content)
        staged_output.replace(output)
