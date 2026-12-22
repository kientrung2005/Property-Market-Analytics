with locations as (
    select distinct
        location_key,
        source_name,
        province_reported,
        district_reported,
        ward_reported
    from {{ ref('stg_valid_listings') }}
)
select
    l.location_key,
    l.source_name,
    l.province_reported,
    l.district_reported,
    l.ward_reported,
    null::text as province_code,
    p.province_name,
    null::text as ward_code,
    null::text as ward_name,
    case
        when p.province_name is not null then 'province_only'
        when l.province_reported is null and l.district_reported is null and l.ward_reported is null then 'unknown'
        else 'unmapped'
    end as mapping_status,
    '{{ var("mapping_version") }}'::text as mapping_version
from locations l
left join {{ ref('provinces') }} p on l.province_reported = p.province_name
