{% set cast_functions %}
        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.try_numeric(value text)
        RETURNS numeric LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        DECLARE result numeric;
        BEGIN
            result := value::numeric;
            IF result::text IN ('NaN', 'Infinity', '-Infinity') THEN
                RETURN NULL;
            END IF;
            RETURN result;
        EXCEPTION WHEN invalid_text_representation OR numeric_value_out_of_range THEN
            RETURN NULL;
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.try_date(value text)
        RETURNS date LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        BEGIN
            IF value !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN
                RETURN NULL;
            END IF;
            RETURN value::date;
        EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN
            RETURN NULL;
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.try_timestamp(value text)
        RETURNS timestamptz LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        BEGIN
            IF value !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?([Zz]|[+-][0-9]{2}:[0-9]{2})$' THEN
                RETURN NULL;
            END IF;
            RETURN value::timestamptz;
        EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN
            RETURN NULL;
        END;
        $fn$;
{% endset %}
{{ config(pre_hook=cast_functions) }}

with extracted as (
    select
        source_file,
        source_record_index,
        raw_payload,
        loaded_at,
        lower(nullif(btrim(raw_payload ->> 'source'), '')) as source_name,
        nullif(btrim(raw_payload ->> 'source_listing_id'), '') as source_listing_id,
        nullif(btrim(raw_payload ->> 'listing_url'), '') as listing_url,
        nullif(btrim(raw_payload ->> 'title'), '') as title,
        nullif(btrim(raw_payload ->> 'description'), '') as description,
        lower(nullif(btrim(raw_payload ->> 'transaction_type'), '')) as transaction_type,
        coalesce(lower(nullif(btrim(raw_payload ->> 'property_type'), '')), 'unknown') as property_type_code,
        nullif(btrim(raw_payload ->> 'price'), '') as price_reported,
        nullif(btrim(raw_payload ->> 'area'), '') as area_reported,
        nullif(btrim(raw_payload ->> 'bedrooms'), '') as bedrooms_reported,
        nullif(btrim(raw_payload ->> 'province'), '') as province_reported,
        nullif(btrim(raw_payload ->> 'district'), '') as district_reported,
        nullif(btrim(raw_payload ->> 'ward'), '') as ward_reported,
        nullif(btrim(raw_payload ->> 'address'), '') as address_reported,
        nullif(btrim(raw_payload ->> 'published_date'), '') as published_date_reported,
        nullif(btrim(raw_payload ->> 'scraped_at'), '') as scraped_at_reported,
        nullif(btrim(raw_payload ->> 'crawl_run_id'), '') as crawl_run_id
    from {{ source('raw', 'raw_listings') }}
), typed as (
    select
        e.*,
        s.source_key,
        {{ adapter.quote(target.schema) }}.try_numeric(price_reported) as price_value,
        {{ adapter.quote(target.schema) }}.try_numeric(area_reported) as area_value,
        {{ adapter.quote(target.schema) }}.try_numeric(bedrooms_reported) as bedrooms_value,
        {{ adapter.quote(target.schema) }}.try_date(published_date_reported) as published_date,
        {{ adapter.quote(target.schema) }}.try_timestamp(scraped_at_reported) as scraped_at,
        case
            when price_reported is null then 'unknown'
            when lower(price_reported) in ('thỏa thuận', 'thoả thuận') then 'negotiable'
            else 'fixed'
        end as price_type
    from extracted e
    left join {{ ref('sources') }} s on e.source_name = s.source_name
), evaluated as (
    select
        t.*,
        md5(jsonb_build_array(source_key, source_listing_id, crawl_run_id)::text) as listing_fact_key,
        md5(jsonb_build_array(source_name, province_reported, district_reported, ward_reported,
            '{{ var("mapping_version") }}')::text) as location_key,
        md5(raw_payload::text) as payload_key,
        jsonb_path_query_array(
            jsonb_build_array(
                case when jsonb_typeof(raw_payload) <> 'object' then
                    jsonb_build_object('field', 'raw_payload', 'code', 'INVALID_RECORD', 'message', 'Expected a JSON object') end,
                case when source_key is null then
                    jsonb_build_object('field', 'source', 'code', 'INVALID_SOURCE', 'message', 'Missing or unsupported source') end,
                case when source_listing_id is null or length(source_listing_id) > 100
                    or jsonb_typeof(raw_payload -> 'source_listing_id') not in ('string', 'number') then
                    jsonb_build_object('field', 'source_listing_id', 'code', 'INVALID_LISTING_ID', 'message', 'Expected a nonempty listing ID of at most 100 characters') end,
                case when transaction_type is null or transaction_type not in ('sale', 'rent') then
                    jsonb_build_object('field', 'transaction_type', 'code', 'INVALID_TRANSACTION', 'message', 'Expected sale or rent') end,
                case when property_type_code not in ('apartment', 'house', 'land', 'room', 'commercial', 'other', 'unknown') then
                    jsonb_build_object('field', 'property_type', 'code', 'INVALID_PROPERTY_TYPE', 'message', 'Unsupported property type') end,
                case when crawl_run_id is null or length(crawl_run_id) > 64 then
                    jsonb_build_object('field', 'crawl_run_id', 'code', 'INVALID_RUN_ID', 'message', 'Missing or oversized crawler run ID') end,
                case when scraped_at is null then
                    jsonb_build_object('field', 'scraped_at', 'code', 'INVALID_SCRAPED_AT', 'message', 'Expected an ISO timestamp with an explicit timezone') end,
                case when published_date_reported is not null and published_date is null then
                    jsonb_build_object('field', 'published_date', 'code', 'INVALID_PUBLISHED_DATE', 'message', 'Expected YYYY-MM-DD or null') end,
                case when price_type = 'fixed' and (
                    price_value is null or price_value <= 0 or round(price_value, 2) <= 0
                    or round(price_value, 2) >= 10000000000000000000000::numeric
                ) then
                    jsonb_build_object('field', 'price', 'code', 'INVALID_PRICE', 'message', 'Expected a positive finite price that fits numeric(24,2)') end,
                case when area_reported is not null and (
                    area_value is null or area_value <= 0 or round(area_value, 2) <= 0
                    or round(area_value, 2) >= 10000000000000000::numeric
                ) then
                    jsonb_build_object('field', 'area', 'code', 'INVALID_AREA', 'message', 'Expected a positive finite area that fits numeric(18,2)') end,
                case when bedrooms_reported is not null and (
                    bedrooms_value is null or bedrooms_value < 0 or bedrooms_value <> trunc(bedrooms_value)
                    or bedrooms_value > 2147483647
                ) then
                    jsonb_build_object('field', 'bedrooms', 'code', 'INVALID_BEDROOMS', 'message', 'Expected a nonnegative integer or null') end
            ), '$[*] ? (@ != null)'
        ) as error_details
    from typed t
), conflicting_keys as (
    select listing_fact_key
    from evaluated
    where jsonb_array_length(error_details) = 0
    group by listing_fact_key
    having count(distinct raw_payload::text) > 1
), ranked as (
    select
        e.*,
        row_number() over (
            partition by e.listing_fact_key, e.payload_key
            order by e.loaded_at, e.source_file, e.source_record_index
        ) as duplicate_rank,
        c.listing_fact_key is not null as has_conflict
    from evaluated e
    left join conflicting_keys c using (listing_fact_key)
)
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
    price_value,
    area_value,
    bedrooms_value,
    province_reported,
    district_reported,
    ward_reported,
    address_reported,
    published_date,
    scraped_at,
    (scraped_at at time zone 'Asia/Ho_Chi_Minh')::date as crawl_date,
    source_file,
    source_record_index,
    raw_payload,
    loaded_at,
    duplicate_rank,
    case when has_conflict then error_details || jsonb_build_array(
        jsonb_build_object('field', 'listing_fact_key', 'code', 'CONFLICTING_DUPLICATE',
            'message', 'Different records share the same source, listing ID and crawler run ID')
    ) else error_details end as error_details
from ranked
