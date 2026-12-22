select
    md5(jsonb_build_array(source_file, source_record_index, '{{ var("validation_version") }}')::text) as quarantine_key,
    source_name,
    source_listing_id,
    crawl_run_id,
    source_file,
    source_record_index,
    raw_payload,
    error_details -> 0 ->> 'code' as error_code,
    error_details -> 0 ->> 'message' as error_message,
    error_details,
    '{{ var("validation_version") }}'::text as validation_version,
    current_timestamp as detected_at
from {{ ref('stg_listings') }}
where jsonb_array_length(error_details) > 0
