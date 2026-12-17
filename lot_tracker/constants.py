"""
Constants for LOT Polish Airlines Cargo (IATA Prefix 080 - LO).
"""

AIRLINE_NAME = "LOT Polish Airlines Cargo (LO)"
AIRLINE_CODE = "LO"
AIRLINE_PREFIX = "080"

LOT_CARGO_DIRECT_URL = "https://cargo-tracking.lot.com/"
LOT_CARGO_API_URL = "https://api.lot.com/cargo/parcel/search"
TRACK_TRACE_AIRCARGO_URL = "https://www.track-trace.com/aircargo"

# Human-readable descriptions for standard IATA / LOT Cargo status codes
LOT_STATUS_DESCRIPTIONS = {
    "BKD": "Booked for transport",
    "RCS": "Received from shipper",
    "FOH": "Freight on hand",
    "PRE": "Prepared for loading on the flight",
    "MAN": "Manifested on the flight",
    "DEP": "Departed on flight",
    "ARR": "Arrived at destination",
    "RCF": "Received from flight",
    "AWR": "Documentation received at station",
    "AWD": "Documentation delivered to consignee",
    "NFD": "Consignee notified of arrival",
    "DLV": "Delivered to consignee",
    "KK": "Confirmed",
    "NN": "Booking on hold",
}
