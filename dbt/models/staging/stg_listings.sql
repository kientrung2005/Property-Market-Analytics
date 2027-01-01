{{ config(post_hook='analyze {{ this }}') }}

select * from {{ ref('stg_nhatot_listings') }}
union all
select * from {{ ref('stg_muaban_listings') }}
union all
select * from {{ ref('stg_bds123_listings') }}
