select
    price_band_key,
    transaction_type,
    band_code,
    band_name,
    band_type,
    min_price_vnd,
    max_price_vnd,
    price_unit,
    sort_order,
    band_version
from {{ ref('price_bands') }}
where band_version = '{{ var("band_version") }}'
