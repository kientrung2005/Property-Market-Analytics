select
    area_band_key,
    band_code,
    band_name,
    band_type,
    min_area_sqm,
    max_area_sqm,
    sort_order
from {{ ref('area_bands') }}
