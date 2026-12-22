"""
Custom exceptions for Lufthansa Cargo tracking.
"""


class LufthansaValidationError(ValueError):
    """Raised when an AWB number fails format or prefix validation."""


class LufthansaShipmentNotFoundError(ValueError):
    """Raised when Lufthansa Cargo reports no shipment for the given AWB (HTTP 404)."""


class LufthansaTrackingError(RuntimeError):
    """Base runtime error for Lufthansa Cargo API or scraper failures."""


class LufthansaRateLimitError(LufthansaTrackingError):
    """Raised when Lufthansa Cargo API rate limits requests (HTTP 429) after retries."""


class LufthansaNetworkError(LufthansaTrackingError):
    """Raised on network/transport errors communicating with Lufthansa Cargo."""
