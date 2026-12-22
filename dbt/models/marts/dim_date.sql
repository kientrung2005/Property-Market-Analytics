with dates as (
    select day::date as full_date
    from generate_series(
        '{{ var("date_start") }}'::date,
        current_date + interval '1 year',
        interval '1 day'
    ) as calendar(day)
    union
    select crawl_date from {{ ref('stg_valid_listings') }}
    union
    select published_date from {{ ref('stg_valid_listings') }} where published_date is not null
), dated as (
    select
        to_char(full_date, 'YYYYMMDD')::integer as date_key,
        full_date,
        extract(day from full_date)::integer as day_of_month,
        extract(isodow from full_date)::integer as day_of_week,
        extract(week from full_date)::integer as iso_week,
        extract(isoyear from full_date)::integer as iso_year,
        date_trunc('week', full_date)::date as week_start_date,
        extract(month from full_date)::integer as month,
        extract(quarter from full_date)::integer as quarter,
        extract(year from full_date)::integer as calendar_year,
        extract(isodow from full_date) in (6, 7) as is_weekend
    from dates
)
select * from dated
union all
select 0, null::date, null::integer, null::integer, null::integer, null::integer,
       null::date, null::integer, null::integer, null::integer, null::boolean
