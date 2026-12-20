"""
Constants for Flydubai Cargo (IATA Prefix 141 - FZ).
"""

AIRLINE_NAME = "Flydubai Cargo (FZ)"
AIRLINE_CODE = "FZ"
AIRLINE_PREFIX = "141"

FZ_BASE_URL = "https://prdonofz.accelya.io/app/offerandorder/"
FZ_TOKEN_URL = "https://prdonofz.accelya.io/api/uaa/guest/oauth/token?productName=offerandorder"
FZ_SEARCH_API_URL = "https://prdonofz.accelya.io/api/order/services/cargo/v1/orders/actions/search?view=summary"
FZ_ORDER_DETAIL_API_URL = "https://prdonofz.accelya.io/api/order/services/cargo/v1/orders/b{booking_ref}"
FZ_APP_ID = "OO002"
FZ_GUEST_BASIC_AUTH = "Basic bWVyY2F0b3I6"
TRACK_TRACE_AIRCARGO_URL = "https://www.track-trace.com/aircargo"
