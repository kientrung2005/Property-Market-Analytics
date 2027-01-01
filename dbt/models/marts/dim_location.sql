{% set s = adapter.quote(target.schema) %}
{{ config(
    indexes=[{'columns': ['location_key'], 'unique': true}],
    post_hook='analyze {{ this }}'
) }}

with prepared_map as materialized (
    select distinct
        province_name,
        {{ s }}.geo_key(province_old) as old_province_key,
        {{ s }}.admin_key(district_old, 'district') as old_district_key,
        {{ s }}.admin_key(ward_old, 'ward') as old_ward_key,
        {{ s }}.admin_key(ward_name_new, 'ward') as new_ward_key,
        substring(lower(ward_old) from '^(phường|xã|thị trấn|đặc khu)(?=[[:space:]])') as old_ward_kind,
        substring(lower(ward_name_new) from '^(phường|xã|thị trấn|đặc khu)(?=[[:space:]])') as new_ward_kind,
        ward_code, ward_name_new, is_full_mapping
    from {{ ref('ward_map') }}
), location_inputs as materialized (
    select distinct
        location_key,
        source_name,
        province_reported,
        district_reported,
        ward_reported,
        province_name,
        district_name,
        ward_name as ward_observed,
        address_system,
        ward_current_hints
    from {{ ref('stg_valid_listings') }}
), ward_aliases as (
    select province_name,
        {{ s }}.admin_key(district_name, 'district') as district_key,
        {{ s }}.admin_key(ward_reported, 'ward') as ward_key,
        {{ s }}.admin_key(ward_lookup, 'ward') as lookup_key
    from {{ ref('ward_aliases') }}
), location_keys as materialized (
    select l.*,
        case when l.province_name = 'Hồ Chí Minh'
                and {{ s }}.admin_key(district_name, 'district') in ('2', '9')
            then {{ s }}.admin_key('Thành phố Thủ Đức', 'district')
            else {{ s }}.admin_key(district_name, 'district') end as district_key,
        coalesce(a.lookup_key, {{ s }}.admin_key(ward_observed, 'ward')) as ward_key,
        {{ s }}.geo_key(province_reported) as reported_province_key,
        substring(lower({{ s }}.clean_admin(normalize(ward_observed, NFC), 'ward'))
            from '^(phường|xã|thị trấn|đặc khu)(?=[[:space:]])') as ward_kind,
        {{ s }}.geo_key(l.province_name) as province_key
    from location_inputs l
    left join ward_aliases a on a.province_name = l.province_name
        and a.district_key = {{ s }}.admin_key(l.district_name, 'district')
        and a.ward_key = {{ s }}.admin_key(l.ward_observed, 'ward')
        and l.address_system is distinct from 'current'
), old_provinces as (
    select distinct province_name, old_province_key from prepared_map
    where old_province_key <> {{ s }}.geo_key(province_name)
), location_values as materialized (
    select l.*, p.old_province_key as old_province_hint
    from location_keys l
    left join old_provinces p on p.province_name = l.province_name
        and p.old_province_key = l.reported_province_key
), known_kinds as (
    select l.location_key
    from location_values l join prepared_map m on m.province_name = l.province_name
        and m.old_ward_key = l.ward_key and m.old_ward_kind = l.ward_kind
        and (l.district_key is null or m.old_district_key = l.district_key)
    union
    select l.location_key
    from location_values l join prepared_map m on m.province_name = l.province_name
        and m.new_ward_key = l.ward_key and m.new_ward_kind = l.ward_kind
), locations as materialized (
    select l.*, k.location_key is not null as kind_known
    from location_values l
    left join known_kinds k using (location_key)
), legacy_matches as (
    select l.location_key, m.ward_code, m.ward_name_new,
        bool_and(m.is_full_mapping) as complete_mapping, true as from_old,
        false as source_current
    from locations l
    join prepared_map m
        on m.province_name = l.province_name
        and (m.old_ward_key = l.ward_key or (
            l.ward_key is null and m.old_ward_key is null
            and l.district_key = m.old_district_key
            and m.new_ward_kind = 'đặc khu' and m.is_full_mapping
        ))
        and (l.ward_kind is null or m.old_ward_kind = l.ward_kind
            or (not l.kind_known and l.district_key is not null))
        and (l.district_key is null or m.old_district_key = l.district_key)
        and (l.old_province_hint is null or m.old_province_key = l.old_province_hint)
    where l.address_system is distinct from 'current'
    group by l.location_key, m.ward_code, m.ward_name_new
), old_names as (
    select distinct l.location_key
    from locations l join prepared_map m
        on m.province_name = l.province_name and m.old_ward_key = l.ward_key
        and (l.ward_kind is null or m.old_ward_kind = l.ward_kind
            or (not l.kind_known and l.district_key is not null))
        and (l.old_province_hint is null or m.old_province_key = l.old_province_hint)
), new_matches as (
    select distinct l.location_key, m.ward_code, m.ward_name_new,
        true as complete_mapping, false as from_old,
        l.address_system = 'current' as source_current
    from locations l
    join prepared_map m
        on m.province_name = l.province_name and m.new_ward_key = l.ward_key
        and (l.ward_kind is null or m.new_ward_kind = l.ward_kind)
    left join old_names old on old.location_key = l.location_key
    where l.address_system is distinct from 'legacy' and (l.address_system = 'current' or l.district_key is null or (
        m.old_district_key = l.district_key
        and (l.old_province_hint is null or m.old_province_key = l.old_province_hint)
        and old.location_key is null
    ))
), base_candidates as (
    select location_key, ward_code, ward_name_new,
        bool_and(complete_mapping) as complete_mapping, bool_or(from_old) as from_old,
        bool_or(source_current) as source_current
    from (
        select * from legacy_matches
        union all
        select * from new_matches
    ) matches
    group by location_key, ward_code, ward_name_new
), base_locations as (
    select distinct location_key from base_candidates
), text_hints as materialized (
    select l.location_key, l.province_name, l.district_key, l.old_province_hint,
        hint.ward_code, hint.ward_name as ward_name_new,
        jsonb_array_length(l.ward_current_hints) as hint_count
    from locations l
    cross join lateral jsonb_to_recordset(l.ward_current_hints) as hint(ward_code text, ward_name text)
), compatible_areas as (
    select distinct h.location_key, h.ward_code
    from text_hints h join prepared_map m on m.province_name = h.province_name
        and m.ward_code = h.ward_code and m.old_district_key = h.district_key
        and (h.old_province_hint is null or m.old_province_key = h.old_province_hint)
), text_matches as materialized (
    select h.location_key, h.ward_code, h.ward_name_new,
        case when bl.location_key is not null then bc.location_key is not null
            else h.district_key is null or a.location_key is not null end as complete_mapping,
        false as from_old, false as source_current, true as from_text,
        h.hint_count
    from text_hints h
    left join base_locations bl using (location_key)
    left join base_candidates bc on bc.location_key = h.location_key and bc.ward_code = h.ward_code
    left join compatible_areas a on a.location_key = h.location_key and a.ward_code = h.ward_code
), resolved_text_locations as (
    select distinct location_key from text_matches where hint_count = 1 and complete_mapping
), candidate_inputs as (
    select bc.*, false as from_text from base_candidates bc
    left join resolved_text_locations t using (location_key)
    where t.location_key is null
    union all
    select location_key, ward_code, ward_name_new, complete_mapping, from_old, source_current, from_text
    from text_matches
), candidates as (
    select location_key, ward_code, ward_name_new, bool_and(complete_mapping) as complete_mapping,
        bool_or(from_old) as from_old, bool_or(source_current) as source_current, bool_or(from_text) as from_text
    from candidate_inputs group by location_key, ward_code, ward_name_new
), resolved as (
    select location_key, count(*) as candidate_count,
        bool_and(complete_mapping) as complete_mapping, bool_or(from_old) as from_old,
        bool_or(source_current) as source_current,
        bool_or(from_text) as from_text,
        min(ward_code) as ward_code, min(ward_name_new) as ward_name,
        jsonb_agg(jsonb_build_object('ward_code', ward_code, 'ward_name', ward_name_new)
            order by ward_code) as ward_candidates
    from candidates
    group by location_key
)
select
    l.location_key,
    l.source_name,
    l.province_reported,
    l.district_reported,
    l.ward_reported,
    p.province_code,
    l.province_name,
    l.district_name,
    l.ward_observed,
    l.address_system,
    l.ward_current_hints,
    l.ward_kind is not null and not l.kind_known and coalesce(r.candidate_count, 0) > 0 as ward_type_fallback,
    case when r.candidate_count = 1 and r.complete_mapping then r.ward_code end as ward_code,
    case when r.candidate_count = 1 and r.complete_mapping then r.ward_name end as ward_name,
    coalesce(r.ward_candidates, '[]'::jsonb) as ward_candidates,
    case
        when r.candidate_count = 1 and r.complete_mapping and r.source_current then 'ward_source_new'
        when r.candidate_count = 1 and r.complete_mapping and r.from_text then 'ward_from_text'
        when r.candidate_count = 1 and r.complete_mapping and r.from_old then 'ward_from_old'
        when r.candidate_count = 1 and r.complete_mapping then 'ward_new_name'
        when r.candidate_count > 0 then 'ambiguous'
        when l.province_name is not null then 'province_only'
        when coalesce(l.province_reported, l.district_reported, l.ward_reported) is null then 'unknown'
        else 'unmapped'
    end as mapping_status
from locations l
left join resolved r using (location_key)
left join {{ ref('provinces') }} p on l.province_name = p.province_name
