from typing import Literal, TypedDict

Transaction = Literal["sale", "rent"]
CrawlTransaction = Literal["sale", "rent", "both"]
SellerType = Literal["professional", "business"]

class RawListing(TypedDict):
    source: str
    source_listing_id: str
    listing_url: str | None
    title: str | None
    description: str | None
    category: str | None
    transaction_type: Transaction
    property_type: str
    price: int | float | Literal["Thỏa thuận"] | None
    area: int | float | None
    bedrooms: int | None
    bathrooms: int | None
    direction: int | str | None
    legal_status: int | str | None
    furnishing: int | str | None
    project_name: str | None
    province: str | None
    district: str | None
    ward: str | None
    street: str | None
    address: str | None
    published_date: str | None
    listing_status: str | None
    scraped_at: str
    crawl_run_id: str


class ListingSummary(TypedDict):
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
    published_date: str | None
    seller_name: str | None
    seller_type: SellerType | None
    scraped_at: str
    crawl_run_id: str


Listing = RawListing | ListingSummary
