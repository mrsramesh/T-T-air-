"""
United Cargo Tracking Package (IATA Prefix 016 - UA).
"""

from united_tracker.constants import (
    AIRLINE_NAME,
    AIRLINE_CODE,
    AIRLINE_PREFIX,
    UNITED_CARGO_DIRECT_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from united_tracker.models import (
    UnitedFlightLeg,
    UnitedMilestone,
    UnitedOverview,
    UnitedTrackingResult,
)
from united_tracker.client import (
    UnitedCargoClient,
    UnitedShipmentNotFoundError,
    UnitedTrackingError,
)

__all__ = [
    "AIRLINE_NAME",
    "AIRLINE_CODE",
    "AIRLINE_PREFIX",
    "UNITED_CARGO_DIRECT_URL",
    "TRACK_TRACE_AIRCARGO_URL",
    "UnitedFlightLeg",
    "UnitedMilestone",
    "UnitedOverview",
    "UnitedTrackingResult",
    "UnitedCargoClient",
    "UnitedShipmentNotFoundError",
    "UnitedTrackingError",
]
