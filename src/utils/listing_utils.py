import json
import sys
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
from io import BytesIO, TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from typing import TypeVar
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
