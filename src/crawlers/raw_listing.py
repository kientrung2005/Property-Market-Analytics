from typing import Literal, TypedDict


class RawListing(TypedDict):
    source: str
    source_listing_id: str
    listing_url: str | None
    title: str | None
    description: str | None
    category: str | None
    transaction_type: Literal["sale", "rent"]
    property_type: str
    price: int | float | None
    area: int | float | None
    bedrooms: int | None
    bathrooms: int | None
    direction: int | str | None
    balcony_direction: int | str | None
    legal_status: int | str | None
    furnishing: int | str | None
    project_name: str | None
    province: str | None
    district: str | None
    ward: str | None
    street: str | None
    address: str | None
    latitude: int | float | None
    longitude: int | float | None
    published_date: str | None
    listing_status: str | None
    image_urls: list[str] | None
    video_url: str | None
    scraped_at: str
    crawl_run_id: str
