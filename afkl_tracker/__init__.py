"""
KLM / Air France-KLM Cargo Tracking Package (IATA Prefix 074 - KL).
"""

from afkl_tracker.constants import (
    AIRLINE_NAME,
    AIRLINE_CODE,
    AIRLINE_PREFIX,
    AFKL_CARGO_DETAIL_URL,
    AFKL_CARGO_API_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from afkl_tracker.models import (
    AfklFlightLeg,
    AfklMilestone,
    AfklOverview,
    AfklTrackingResult,
)
from afkl_tracker.client import (
    AfklCargoClient,
    AfklShipmentNotFoundError,
    AfklTrackingError,
)

__all__ = [
    "AIRLINE_NAME",
    "AIRLINE_CODE",
    "AIRLINE_PREFIX",
    "AFKL_CARGO_DETAIL_URL",
    "AFKL_CARGO_API_URL",
    "TRACK_TRACE_AIRCARGO_URL",
    "AfklFlightLeg",
    "AfklMilestone",
    "AfklOverview",
    "AfklTrackingResult",
    "AfklCargoClient",
    "AfklShipmentNotFoundError",
    "AfklTrackingError",
]
