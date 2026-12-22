select property_type_key, property_type_code, property_type_name
from {{ ref('property_types') }}
