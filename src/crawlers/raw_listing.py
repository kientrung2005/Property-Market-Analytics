from typing import Literal, TypedDict

Transaction = Literal["sale", "rent"]
CrawlTransaction = Literal["sale", "rent", "both"]

class RawListing(TypedDict):
    source: str
    source_listing_id: str
    listing_url: str | None
    title: str | None
    description: str | None
    transaction_type: Transaction
    property_type: str
    price: int | float | Literal["Thỏa thuận"] | None
    area: int | float | None
    bedrooms: int | None
    province: str | None
    district: str | None
    ward: str | None
    address: str | None
    address_system: Literal["current", "legacy"] | None
    published_date: str | None
    scraped_at: str
    crawl_run_id: str


Listing = RawListing
