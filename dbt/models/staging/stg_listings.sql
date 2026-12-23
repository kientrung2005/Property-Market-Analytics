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

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.bedroom_candidates(value text)
        RETURNS integer[] LANGUAGE plpgsql IMMUTABLE AS $fn$
        DECLARE
            content text;
            matches text[];
            candidates integer[] := ARRAY[]::integer[];
        BEGIN
            IF value IS NULL THEN RETURN candidates; END IF;
            content := lower(regexp_replace(replace(replace(value, '&nbsp;', ' '), chr(160), ' '), '<[^>]*>', ' ', 'g'));
            IF content ~ '(^|[^[:alnum:]])[0-9]+[[:space:]]*([-–—/+]|đến|tới|hoặc|hay|or)[[:space:]]*[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)'
                OR content ~ '(^|[^[:alnum:]])[0-9]+[.,][[:space:]]*[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)'
                OR content ~ '(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)[[:space:]]*[:=]?[[:space:]]*[0-9]+[[:space:]]*([-–—/+]|đến|tới|hoặc|hay|or)[[:space:]]*[0-9]+'
                OR content ~ '(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)[[:space:]]*[:=][[:space:]]*[0-9]+[.,][[:space:]]*[0-9]+'
                OR content ~ '[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ\M|phong[[:space:]]*ngu\M|bedrooms?\M)[[:space:]]*[+][[:space:]]*[0-9]+\M'
                OR content ~ '\m(từ|tu|ít nhất|it nhat|tối thiểu|toi thieu|hơn|hon|trên|tren)[[:space:]]+[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)'
                OR content ~ '[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ\M|phong[[:space:]]*ngu\M|bedrooms?\M)[[:space:]]*(trở lên|tro len|trở xuống|tro xuong|/[[:space:]]*(tầng|tang|căn|can)\M)'
                OR content ~ '\m(mỗi|moi)[[:space:]]+(tầng|tang|căn|can)[[:space:]]+(có[[:space:]]+|co[[:space:]]+|gồm[[:space:]]+|gom[[:space:]]+)?[0-9]+[[:space:]]*(pn\M|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)'
            THEN RETURN NULL; END IF;
            FOR matches IN SELECT regexp_matches(content,
                '(^|[^[:alnum:]+/.-])([0-9]{1,3})[[:space:]]*(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)(?=[^[:alnum:]]|$)', 'g')
            LOOP candidates := array_append(candidates, matches[2]::integer); END LOOP;
            FOR matches IN SELECT regexp_matches(content,
                '(^|[^[:alnum:]])(pn|phòng[[:space:]]*ngủ|phong[[:space:]]*ngu|bedrooms?)([[:space:]]*[:=][[:space:]]*)([0-9]{1,3})(?=[^[:alnum:]+/-]|$)', 'g')
            LOOP candidates := array_append(candidates, matches[4]::integer); END LOOP;
            RETURN ARRAY(SELECT DISTINCT n FROM unnest(candidates) AS n ORDER BY n);
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.geo_key(value text)
        RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $fn$
            SELECT regexp_replace(regexp_replace(
                replace(translate(normalize(lower(btrim(value)), NFD),
                    U&'\0300\0301\0303\0309\0323\0302\0306\031B', ''), 'đ', 'd'),
                '^(tinh|thanh pho|tp)[.]?[[:space:]]*', ''), '[^a-z0-9]', '', 'g');
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.clean_admin(value text, kind text)
        RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        DECLARE content text := nullif(btrim(regexp_replace(replace(value, chr(160), ' '), '[[:space:]]+', ' ', 'g')), '');
        BEGIN
            IF kind = 'ward' THEN
                content := regexp_replace(content, '^(phường[[:space:]]+|p[.][[:space:]]*|p[[:space:]]+)', 'Phường ', 'i');
                content := regexp_replace(content, '^(xã[[:space:]]+|x[.][[:space:]]*|x[[:space:]]+)', 'Xã ', 'i');
                content := regexp_replace(content, '^(thị trấn[[:space:]]+|tt[.][[:space:]]*)', 'Thị trấn ', 'i');
                content := regexp_replace(content, '^đặc khu[[:space:]]+', 'Đặc khu ', 'i');
            ELSIF kind = 'district' THEN
                content := regexp_replace(content, '^(quận[[:space:]]+|q[.][[:space:]]*|q[[:space:]]+)', 'Quận ', 'i');
                content := regexp_replace(content, '^(huyện[[:space:]]+|h[.][[:space:]]*|h[[:space:]]+)', 'Huyện ', 'i');
                content := regexp_replace(content, '^(thị xã[[:space:]]+|tx[.][[:space:]]*)', 'Thị xã ', 'i');
                content := regexp_replace(content, '^(thành phố[[:space:]]+|tp[.][[:space:]]*|tp[[:space:]]+)', 'Thành phố ', 'i');
            END IF;
            RETURN content;
        END;
        $fn$;

        CREATE OR REPLACE FUNCTION {{ adapter.quote(target.schema) }}.address_admin(value text, kind text)
        RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT AS $fn$
        DECLARE candidates text[];
        BEGIN
            SELECT array_agg(DISTINCT {{ adapter.quote(target.schema) }}.clean_admin(btrim(part), kind))
            INTO candidates
            FROM regexp_split_to_table(value, E'[,;\n\r]+') AS part
            WHERE (kind = 'ward' AND btrim(part) ~* '^(phường[[:space:]]+|xã[[:space:]]+|thị trấn[[:space:]]+|đặc khu[[:space:]]+|p[.]|p[[:space:]]+|x[.]|x[[:space:]]+|tt[.])')
               OR (kind = 'district' AND btrim(part) ~* '^(quận[[:space:]]+|huyện[[:space:]]+|thị xã[[:space:]]+|q[.]|q[[:space:]]+|h[.]|h[[:space:]]+|tx[.])');
            RETURN CASE WHEN cardinality(candidates) = 1 THEN candidates[1] END;
        END;
        $fn$;
{% endset %}
{{ config(pre_hook=cast_functions) }}

with province_aliases as (
    select province_name, unnest(string_to_array(alias_keys, '|')) as alias_key
    from {{ ref('provinces') }}
), extracted as (
    select
        r.source_file,
        r.source_record_index,
        to_jsonb(r) - array['id', 'source_file', 'source_record_index', 'loaded_at']::text[] as raw_payload,
        r.loaded_at,
        lower(nullif(btrim(r.source::text), '')) as source_name,
        nullif(btrim(r.source_listing_id::text), '') as source_listing_id,
        nullif(btrim(r.listing_url::text), '') as listing_url,
        nullif(btrim(r.title::text), '') as title,
        nullif(btrim(r.description::text), '') as description,
        lower(nullif(btrim(r.transaction_type::text), '')) as transaction_type,
        coalesce(lower(nullif(btrim(r.property_type::text), '')), 'unknown') as property_type_code,
        nullif(btrim(r.price::text), '') as price_reported,
        nullif(btrim(r.area::text), '') as area_reported,
        nullif(btrim(r.bedrooms::text), '') as bedrooms_reported,
        nullif(btrim(r.province::text), '') as province_reported,
        nullif(btrim(r.district::text), '') as district_reported,
        nullif(btrim(r.ward::text), '') as ward_reported,
        nullif(btrim(r.address::text), '') as address_reported,
        nullif(btrim(r.published_date::text), '') as published_date_reported,
        nullif(btrim(r.scraped_at::text), '') as scraped_at_reported,
        nullif(btrim(r.crawl_run_id::text), '') as crawl_run_id
    from {{ source('raw', 'raw_listings') }} r
), typed as (
    select
        e.*,
        s.source_key,
        {{ adapter.quote(target.schema) }}.try_numeric(price_reported) as price_value,
        {{ adapter.quote(target.schema) }}.try_numeric(area_reported) as area_value,
        {{ adapter.quote(target.schema) }}.try_numeric(bedrooms_reported) as bedrooms_reported_value,
        {{ adapter.quote(target.schema) }}.try_date(published_date_reported) as published_date,
        {{ adapter.quote(target.schema) }}.try_timestamp(scraped_at_reported) as scraped_at,
        case
            when price_reported is null then 'unknown'
            when lower(btrim(regexp_replace(replace(price_reported, chr(160), ' '), '[[:space:]]+', ' ', 'g'))) in ('thỏa thuận', 'thoả thuận') then 'negotiable'
            else 'fixed'
        end as price_type
    from extracted e
    left join {{ ref('sources') }} s on e.source_name = s.source_name
), hints as (
    select
        t.*,
        case when bedrooms_reported is null and property_type_code not in ('land', 'commercial')
            then {{ adapter.quote(target.schema) }}.bedroom_candidates(title) else array[]::integer[] end as title_bedrooms,
        case when bedrooms_reported is null and property_type_code not in ('land', 'commercial')
            then {{ adapter.quote(target.schema) }}.bedroom_candidates(description) else array[]::integer[] end as description_bedrooms,
        coalesce(p.province_name, ap.province_name) as province_name,
        {{ adapter.quote(target.schema) }}.clean_admin(coalesce(district_reported,
            case when ward_reported is null then {{ adapter.quote(target.schema) }}.address_admin(address_reported, 'district') end), 'district') as district_name,
        {{ adapter.quote(target.schema) }}.clean_admin(coalesce(ward_reported,
            {{ adapter.quote(target.schema) }}.address_admin(address_reported, 'ward')), 'ward') as ward_name,
        nullif(btrim(regexp_replace(regexp_replace(replace(address_reported, chr(160), ' '),
            '[[:space:]]+', ' ', 'g'), '[[:space:]]*,[[:space:]]*', ', ', 'g'), ' ,'), '') as address_clean
    from typed t
    left join province_aliases p on {{ adapter.quote(target.schema) }}.geo_key(province_reported) = p.alias_key
    left join province_aliases ap on p.province_name is null
        and {{ adapter.quote(target.schema) }}.geo_key(
            regexp_replace(substring(btrim(address_reported, ' ,') from E'[^,;\n\r]+$'),
                '[[:space:]]*\((cũ|mới)\)[[:space:]]*$', '', 'i')
        ) = ap.alias_key
), enriched as (
    select
        h.*,
        case
            when bedrooms_reported is not null then bedrooms_reported_value
            when title_bedrooms is null or description_bedrooms is null then null
            when cardinality(c.candidates) = 1 then c.candidates[1]
        end as bedrooms_value,
        case
            when bedrooms_reported is not null then 'source'
            when title_bedrooms is null or description_bedrooms is null or cardinality(c.candidates) > 1 then 'ambiguous'
            when cardinality(title_bedrooms) = 1 then 'title'
            when cardinality(description_bedrooms) = 1 then 'description'
            else 'unknown'
        end as bedrooms_source
    from hints h
    left join lateral (
        select array_agg(distinct n) as candidates
        from unnest(h.title_bedrooms || h.description_bedrooms) as n
    ) c on true
), evaluated as (
    select
        t.*,
        md5(jsonb_build_array(source_key, source_listing_id, crawl_run_id)::text) as listing_fact_key,
        md5(jsonb_build_array(source_name, province_reported, district_reported, ward_reported,
            province_name, district_name, ward_name,
            '{{ var("mapping_version") }}')::text) as location_key,
        md5(raw_payload::text) as payload_key,
        jsonb_path_query_array(
            jsonb_build_array(
                case when source_key is null then
                    jsonb_build_object('field', 'source', 'code', 'INVALID_SOURCE', 'message', 'Missing or unsupported source') end,
                case when source_listing_id is null or length(source_listing_id) > 100 then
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
    from enriched t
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
    bedrooms_source,
    province_reported,
    district_reported,
    ward_reported,
    province_name,
    district_name,
    ward_name,
    address_reported,
    address_clean,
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
