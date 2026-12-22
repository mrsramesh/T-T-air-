"""
Unit and live integration tests for lufthansa_tracker (API-first, rate-limit guard,
manual delay, and Playwright DOM scraper fallback).
"""

import time
from unittest.mock import MagicMock, patch

import pytest
import requests

from lufthansa_tracker import (
    LufthansaBrowserTracker,
    LufthansaCargoClient,
    LufthansaShipmentNotFoundError,
    LufthansaTrackingError,
    LufthansaValidationError,
)


def _mock_response(status_code: int, json_data=None, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


SAMPLE_API_PAYLOAD = {
    "awbDetails": {
        "originAirport": {"airportCode": "DEL", "airportName": "Delhi"},
        "destinationAirport": {"airportCode": "SDQ", "airportName": "Santo Domingo"},
        "piecesInformation": {"piecesCount": 15, "piecesWeight": 217.5, "piecesVolume": 0.97},
        "latestEvent": "NFD",
        "product": {"productName": "General Cargo", "productCode": "YNZ", "specialCargoCodes": ["GEN"]},
    },
    "flightInformation": [
        {
            "flightNumber": "LH761",
            "flightDate": "2026-12-14",
            "originAirport": {"airportCode": "DEL", "airportName": "Delhi"},
            "destinationAirport": {"airportCode": "FRA", "airportName": "Frankfurt"},
        }
    ],
    "statusHistories": [
        {
            "cargoEventType": "NFD",
            "stationAirport": {"airportCode": "SDQ"},
            "actualCargoEvent": {
                "eventDateTime": "2026-12-17T09:00:00-04:00",
                "pieceInformation": {"piecesCount": 15, "piecesWeight": 217.5},
            },
            "planedCargoEvent": {},
        }
    ],
    "bookingDetailsInformation": {"lastBookingDetails": {"bookingSegments": []}},
}


def test_normalize_awb_valid_and_invalid():
    client = LufthansaCargoClient(min_delay_sec=0)
    assert client.normalize_awb("020-27604802") == ("020", "27604802")
    assert client.normalize_awb("27604802") == ("020", "27604802")
    assert client.normalize_awb("020 27604802") == ("020", "27604802")

    with pytest.raises(LufthansaValidationError):
        client.normalize_awb("176-12345678")

    with pytest.raises(LufthansaValidationError):
        client.normalize_awb("12345")


def test_manual_delay_enforced_between_api_calls():
    client = LufthansaCargoClient(min_delay_sec=0.15, max_retries=1)
    with patch.object(client.session, "get", return_value=_mock_response(200, SAMPLE_API_PAYLOAD)):
        t0 = time.monotonic()
        r1 = client.track("020-27604802")
        r2 = client.track("020-27604802")
        elapsed = time.monotonic() - t0

    assert r1.data_source == "api"
    assert r2.data_source == "api"
    assert elapsed >= 0.14


def test_rate_limit_429_retries_then_falls_back_to_scraper():
    client = LufthansaCargoClient(min_delay_sec=0, max_retries=2, backoff_base_sec=0.05)
    resp_429 = _mock_response(429, headers={"Retry-After": "0.05"})

    mock_scraped = LufthansaBrowserTracker.parse_scraped_text(
        "DEL -> SDQ 15 pcs 217.5 kg 0.97 m3 NFD LH761",
        full_awb="02027604802",
        formatted_awb="020-27604802",
    )

    with patch.object(client.session, "get", return_value=resp_429) as mock_get, patch(
        "lufthansa_tracker.client.LufthansaBrowserTracker.scrape_tracking_data",
        return_value=mock_scraped,
    ) as mock_scrape:
        res = client.track("020-27604802")

    assert mock_get.call_count == 2
    assert mock_scrape.call_count == 1
    assert res.data_source == "scraper"
    assert res.fallback_used is True
    assert "429" in (res.api_error or "")


def test_network_error_falls_back_to_scraper():
    client = LufthansaCargoClient(min_delay_sec=0, max_retries=1)
    mock_scraped = LufthansaBrowserTracker.parse_scraped_text(
        "DEL -> SDQ 15 pcs 217.5 kg NFD LH761",
        full_awb="02027604802",
        formatted_awb="020-27604802",
    )

    with patch.object(client.session, "get", side_effect=requests.ConnectionError("DNS down")), patch(
        "lufthansa_tracker.client.LufthansaBrowserTracker.scrape_tracking_data",
        return_value=mock_scraped,
    ):
        res = client.track("020-27604802")

    assert res.data_source == "scraper"
    assert res.fallback_used is True
    assert "DNS down" in (res.api_error or "")


def test_403_falls_back_to_stealth_browser_api_then_scraper():
    client = LufthansaCargoClient(min_delay_sec=0, max_retries=1)
    with patch.object(client.session, "get", return_value=_mock_response(403)), patch.object(
        client, "_fetch_via_stealth_browser", return_value=SAMPLE_API_PAYLOAD
    ):
        res = client.track("020-27604802")

    assert res.data_source == "api_stealth_browser"
    assert res.fallback_used is True
    assert res.overview.origin.code == "DEL"
    assert res.overview.destination.code == "SDQ"


def test_404_does_not_trigger_scraper_fallback():
    client = LufthansaCargoClient(min_delay_sec=0, max_retries=1)
    with patch.object(client.session, "get", return_value=_mock_response(404)), patch(
        "lufthansa_tracker.client.LufthansaBrowserTracker.scrape_tracking_data"
    ) as mock_scrape:
        with pytest.raises(LufthansaShipmentNotFoundError):
            client.track("020-00000000")

    mock_scrape.assert_not_called()


def test_api_only_mode_disables_fallback():
    client = LufthansaCargoClient(min_delay_sec=0, max_retries=1, mode="api_only")
    with patch.object(client.session, "get", side_effect=requests.Timeout("timeout")), patch(
        "lufthansa_tracker.client.LufthansaBrowserTracker.scrape_tracking_data"
    ) as mock_scrape:
        with pytest.raises(LufthansaTrackingError):
            client.track("020-27604802")

    mock_scrape.assert_not_called()


def test_live_lufthansa_api_02027604802():
    client = LufthansaCargoClient(min_delay_sec=0.5)
    res = client.track("020-27604802", mode="api_only")
    assert res.data_source == "api"
    assert res.fallback_used is False
    assert res.formatted_awb == "020-27604802"
    assert res.overview.origin.code == "DEL"
    assert res.overview.destination.code == "SDQ"
    assert res.overview.pieces == 15
    assert res.overview.gross_weight == 217.5
    assert len(res.flights) > 0
    assert len(res.status_history) > 0


def test_live_lufthansa_scraper_fallback_02027604802():
    client = LufthansaCargoClient(min_delay_sec=0)
    res = client.track("020-27604802", mode="scraper_only")
    assert res.data_source == "scraper"
    assert res.formatted_awb == "020-27604802"
    assert res.overview.origin.code == "DEL"
    assert res.overview.destination.code == "SDQ"
    assert res.overview.pieces == 15
    assert res.overview.gross_weight == 217.5
    assert res.overview.latest_event == "NFD"
    assert len(res.flights) > 0
    assert len(res.status_history) > 0
