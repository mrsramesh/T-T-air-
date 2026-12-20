"""
Flydubai Cargo Tracking Package (IATA Prefix 141 - FZ).
"""

from fz_tracker.constants import (
    AIRLINE_NAME,
    AIRLINE_CODE,
    AIRLINE_PREFIX,
    FZ_BASE_URL,
    FZ_TOKEN_URL,
    FZ_SEARCH_API_URL,
    FZ_ORDER_DETAIL_API_URL,
    FZ_APP_ID,
    TRACK_TRACE_AIRCARGO_URL,
)
from fz_tracker.models import (
    FZFlightLeg,
    FZMilestone,
    FZOverview,
    FZTrackingResult,
)
from fz_tracker.client import (
    FZCargoClient,
    FZShipmentNotFoundError,
    FZTrackingError,
)

__all__ = [
    "AIRLINE_NAME",
    "AIRLINE_CODE",
    "AIRLINE_PREFIX",
    "FZ_BASE_URL",
    "FZ_TOKEN_URL",
    "FZ_SEARCH_API_URL",
    "FZ_ORDER_DETAIL_API_URL",
    "FZ_APP_ID",
    "TRACK_TRACE_AIRCARGO_URL",
    "FZFlightLeg",
    "FZMilestone",
    "FZOverview",
    "FZTrackingResult",
    "FZCargoClient",
    "FZShipmentNotFoundError",
    "FZTrackingError",
]
