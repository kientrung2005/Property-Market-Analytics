select
    price_band_key,
    transaction_type,
    band_code,
    band_name,
    band_type,
    min_price_vnd,
    max_price_vnd,
    price_unit,
    sort_order
from {{ ref('price_bands') }}
