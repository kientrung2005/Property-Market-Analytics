{% set schema = adapter.quote(target.schema) %}
with province_aliases as (
    select unnest(string_to_array(alias_keys, '|')) as alias_key
    from {{ ref('provinces') }}
), ward_admin_keys as materialized (
    select ward_code, array_agg(distinct name_key) as names
    from {{ ref('ward_map') }}
    cross join lateral (values
        ({{ schema }}.admin_key(district_old, 'district')),
        ({{ schema }}.admin_key(ward_old, 'ward'))
    ) old_names(name_key)
    where name_key is not null
    group by ward_code
)
select
    s.listing_fact_key,
    ds.source_key,
    s.source_listing_id,
    s.crawl_run_id,
    l.location_key,
    p.property_type_key,
    cd.date_key as crawl_date_key,
    coalesce(pd.date_key, 0) as published_date_key,
    pb.price_band_key,
    ab.area_band_key,
    s.transaction_type,
    s.listing_url,
    s.title,
    s.description,
    s.address_reported,
    s.address_system,
    s.address_clean,
    s.address_source,
    case when l.ward_code is not null and (
        ad.detail is null or regexp_replace(ad.detail,
            '\m(liên[[:space:]]+phường|liên[[:space:]]+huyện|huyện[[:space:]]+lộ|(đường|phố)[[:space:]]+xã[[:space:]]+đàn)\M', '', 'gi')
            !~* '\m(phường|quận|xã|huyện|thành phố)\M'
    ) then concat_ws(', ', ad.detail, l.ward_name, l.province_name) end as address_normalized,
    s.price_vnd,
    s.price_type,
    s.area_sqm,
    s.bedrooms,
    s.bedrooms_source,
    case when s.price_vnd is not null and s.area_sqm > 0
        then s.price_vnd / s.area_sqm end as price_per_sqm_vnd,
    s.scraped_at,
    s.source_file,
    s.source_record_index,
    s.loaded_at
from {{ ref('stg_valid_listings') }} s
left join {{ ref('dim_source') }} ds on s.source_key = ds.source_key
left join {{ ref('dim_property_type') }} p on s.property_type_code = p.property_type_code
left join {{ ref('dim_location') }} l on s.location_key = l.location_key
left join ward_admin_keys old_admin on l.ward_code = old_admin.ward_code
left join lateral (
    select string_agg(btrim(part), ', ' order by position) as detail
    from regexp_split_to_table(case when normalize(coalesce(s.address_clean, ''), NFC)
        ~* '^[^[:alnum:]]*(bán|cho[[:space:]]+thuê|cần[[:space:]]+bán|chính[[:space:]]+chủ)\M'
        then '' else coalesce(s.address_clean, '') end, E'[,;\n\r]+')
        with ordinality as parts(raw_part, position)
    cross join lateral (select {{ schema }}.address_part(raw_part) as part offset 0) cleaned
    where nullif(btrim(part), '') is not null
        and btrim(part) !~* '^(phường[[:space:]]|xã[[:space:]]|thị trấn[[:space:]]|đặc khu[[:space:]]|quận[[:space:]]|huyện[[:space:]]|thị xã[[:space:]]|thành phố[[:space:]]|p[.]|q[.]|x[.]|h[.]|tt[.]|tx[.]|tp[.]|[pq][[:space:]]*[0-9]+[[:space:]]*$)'
        and {{ schema }}.geo_key(part) <> all(array_remove(array[
            {{ schema }}.geo_key(s.province_reported), {{ schema }}.geo_key(l.province_name),
            {{ schema }}.geo_key(s.district_reported), {{ schema }}.geo_key(l.district_name),
            {{ schema }}.geo_key(s.ward_reported), {{ schema }}.geo_key(l.ward_observed),
            {{ schema }}.geo_key(l.ward_name),
            {{ schema }}.admin_key(l.district_name, 'district'),
            {{ schema }}.admin_key(s.ward_reported, 'ward'),
            {{ schema }}.admin_key(l.ward_observed, 'ward'),
            {{ schema }}.admin_key(l.ward_name, 'ward')], null))
        and {{ schema }}.geo_key(part) <> all(coalesce(old_admin.names, array[]::text[]))
        and not exists (
            select 1 from province_aliases pa where pa.alias_key = {{ schema }}.geo_key(part)
        )
) ad on true
left join {{ ref('dim_date') }} cd on s.crawl_date = cd.full_date
left join {{ ref('dim_date') }} pd on s.published_date = pd.full_date
left join {{ ref('dim_price_band') }} pb
    on s.transaction_type = pb.transaction_type
    and (
        (s.price_type = 'fixed' and pb.band_type = 'numeric'
            and s.price_vnd >= pb.min_price_vnd
            and (s.price_vnd < pb.max_price_vnd or pb.max_price_vnd is null))
        or s.price_type = pb.band_type
    )
left join {{ ref('dim_area_band') }} ab
    on (s.area_sqm is null and ab.band_type = 'unknown')
    or (s.area_sqm is not null and ab.band_type = 'numeric'
        and s.area_sqm >= ab.min_area_sqm
        and (s.area_sqm < ab.max_area_sqm or ab.max_area_sqm is null))
