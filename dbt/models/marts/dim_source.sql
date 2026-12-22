select source_key, source_name, source_url
from {{ ref('sources') }}
