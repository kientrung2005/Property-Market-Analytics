select
    area_band_key,
    band_code,
    band_name,
    band_type,
    min_area_sqm,
    max_area_sqm,
    sort_order,
    band_version
from {{ ref('area_bands') }}
where band_version = '{{ var("band_version") }}'
