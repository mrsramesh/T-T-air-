"""
Thai Airways Cargo Tracking Package (IATA Prefix 217 - TG).
"""

from thai_tracker.constants import (
    AIRLINE_NAME,
    AIRLINE_CODE,
    AIRLINE_PREFIX,
    THAI_CARGO_DIRECT_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from thai_tracker.models import (
    ThaiFlightLeg,
    ThaiMilestone,
    ThaiOverview,
    ThaiTrackingResult,
)
from thai_tracker.client import (
    ThaiCargoClient,
    ThaiShipmentNotFoundError,
    ThaiTrackingError,
)

__all__ = [
    "AIRLINE_NAME",
    "AIRLINE_CODE",
    "AIRLINE_PREFIX",
    "THAI_CARGO_DIRECT_URL",
    "TRACK_TRACE_AIRCARGO_URL",
    "ThaiFlightLeg",
    "ThaiMilestone",
    "ThaiOverview",
    "ThaiTrackingResult",
    "ThaiCargoClient",
    "ThaiShipmentNotFoundError",
    "ThaiTrackingError",
]
