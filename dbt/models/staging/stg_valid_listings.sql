{{ config(
    indexes=[
        {'columns': ['location_key']},
        {'columns': ['listing_fact_key'], 'unique': true}
    ],
    post_hook='analyze {{ this }}'
) }}

select
    listing_fact_key,
    source_key,
    source_name,
    source_listing_id,
    crawl_run_id,
    location_key,
    listing_url,
    title,
    description,
    transaction_type,
    property_type_code,
    price_type,
    case when price_type = 'fixed' then price_value::numeric(24,2) end as price_vnd,
    area_value as area_sqm,
    bedrooms_value::integer as bedrooms,
    bedrooms_source,
    province_reported,
    district_reported,
    ward_reported,
    province_name,
    district_name,
    ward_name,
    ward_current_hints,
    address_reported,
    address_system,
    address_clean,
    address_source,
    published_date,
    scraped_at,
    crawl_date,
    source_file,
    source_record_index,
    loaded_at
from {{ ref('stg_listings') }}
where jsonb_array_length(error_details) = 0
  and duplicate_rank = 1
