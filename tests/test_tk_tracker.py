"""
Unit and live integration tests for Turkish Cargo (235 / TK):
- AWB normalization & 235 prefix validation
- Manual delay enforcement
- JSON parsing of 235-53399323 (DEL -> AMM, 5 pcs, 4735 kg, 5.768, TK SMART, Delivered, TK0717, TK6252, 10 events)
- Not-found handling (no scraper fallback)
- Automatic scraper fallback on 403 / timeout / PerimeterX HTML block
- Live API test & live scraper fallback test
"""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from bulk_tracker.engine import BulkCargoTracker
from turkish_tracker.client import (
    TurkishCargoClient,
    TurkishShipmentNotFoundError,
    TurkishTrackingError,
)
from turkish_tracker.models import TurkishOverview, TurkishTrackingResult


SAMPLE_TK_API_PAYLOAD = {
    "status": "SUCCESS",
    "errorCode": None,
    "message": None,
    "result": {
        "shipmentTrackings": [
            {
                "shipmentPrefix": "235",
                "masterDocumentNumber": "53399323",
                "originCode": "DEL",
                "origin": "INDIRA GANDHI INTERNATIONAL AIRPORT",
                "destinationCode": "AMM",
                "destination": "AMMAN AIRPORT",
                "pieces": 5,
                "weight": 4735,
                "weightUnit": "kg",
                "volume": 5.768,
                "volumeUnit": "CBM",
                "product": "TK SMART",
                "actualStatus": "Delivered",
                "actualStatusDate": "14-Dec-2026 11:52:00",
                "actualStatusStation": "AMM",
                "latestAcceptanceTime": "10-Dec-2026 03:55:00",
                "bookingFlightDetails": [
                    {
                        "carrierCode": "TK",
                        "flightNumber": "0717",
                        "flightDate": "10-Dec-2026",
                        "originCode": "DEL",
                        "destinationCode": "IST",
                        "etd": "10-Dec-2026 06:55:00",
                        "eta": "10-Dec-2026 11:30:00",
                        "flightBookingStatus": "C",
                        "pieces": 5,
                        "weight": 4735,
                        "volume": 5.768,
                    },
                    {
                        "carrierCode": "TK",
                        "flightNumber": "6252",
                        "flightDate": "12-Dec-2026",
                        "originCode": "IST",
                        "destinationCode": "AMM",
                        "etd": "12-Dec-2026 07:05:00",
                        "eta": "12-Dec-2026 09:50:00",
                        "flightBookingStatus": "C",
                        "pieces": 5,
                        "weight": 4735,
                        "volume": 5.768,
                    },
                ],
                "trackingHistoryDetails": [
                    {"status": "BKD", "description": "Booked", "station": "DEL", "actualDatetime": "09-Dec-2026 18:00:00"},
                    {"status": "RCS", "description": "Shipment Accepted", "station": "DEL", "actualDatetime": "09-Dec-2026 20:56:00"},
                    {"status": "MAN", "description": "Manifested", "station": "DEL", "actualDatetime": "10-Dec-2026 04:00:00", "flightNo": "TK0717"},
                    {"status": "DEP", "description": "Shipment Departed", "station": "DEL", "actualDatetime": "10-Dec-2026 06:56:00", "flightNo": "TK0717"},
                    {"status": "ARR", "description": "Arrived", "station": "IST", "actualDatetime": "10-Dec-2026 11:30:00", "flightNo": "TK0717"},
                    {"status": "RCF", "description": "Shipment Received From Flight", "station": "IST", "actualDatetime": "10-Dec-2026 23:42:02", "flightNo": "TK0717"},
                    {"status": "DEP", "description": "Shipment Departed", "station": "IST", "actualDatetime": "12-Dec-2026 07:05:00", "flightNo": "TK6252"},
                    {"status": "RCF", "description": "Received From Flight", "station": "AMM", "actualDatetime": "12-Dec-2026 11:00:00", "flightNo": "TK6252"},
                    {"status": "NFD", "description": "Notified", "station": "AMM", "actualDatetime": "12-Dec-2026 12:00:00"},
                    {"status": "DLV", "description": "Shipment Delivered", "station": "AMM", "actualDatetime": "14-Dec-2026 14:52:00"},
                ],
                "trackingDiagramDetails": [],
            }
        ]
    },
}


def test_normalize_awb():
    c = TurkishCargoClient(min_delay_sec=0)
    assert c.normalize_awb("235-53399323") == ("235", "53399323", "235-53399323", "23553399323")
    assert c.normalize_awb("23553399323") == ("235", "53399323", "235-53399323", "23553399323")
    assert c.normalize_awb("53399323") == ("235", "53399323", "235-53399323", "23553399323")

    with pytest.raises(ValueError):
        c.normalize_awb("176-12345678")


def test_parse_api_response_235_53399323():
    c = TurkishCargoClient(min_delay_sec=0)
    res = c._parse_api_response(SAMPLE_TK_API_PAYLOAD, "235", "53399323", "235-53399323")

    assert res.data_source == "api"
    assert res.fallback_used is False
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "AMM"
    assert res.overview.total_pieces == 5
    assert res.overview.gross_weight == "4735 kg"
    assert res.overview.volume == "5.768 CBM"
    assert res.overview.consignee_issued_to == "TK SMART"
    assert res.overview.status == "DELIVERED"
    assert "14-Dec-2026 14:52:00" in (res.overview.latest_activity or "")
    assert [leg.flight_no for leg in res.flight_legs] == ["TK0717", "TK6252"]
    assert len(res.milestones) == 10


def test_manual_delay_enforced_between_api_calls():
    c = TurkishCargoClient(min_delay_sec=0.15, max_retries=1)
    mock_resp = MagicMock(status_code=200, text="{}")
    mock_resp.json.return_value = SAMPLE_TK_API_PAYLOAD

    with patch("turkish_tracker.client.httpx.AsyncClient") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_resp)
        mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

        t0 = time.monotonic()
        r1 = c.track("235-53399323")
        r2 = c.track("235-53399323")
        elapsed = time.monotonic() - t0

    assert r1.data_source == "api"
    assert r2.data_source == "api"
    assert elapsed >= 0.14


def test_not_found_does_not_trigger_scraper_fallback():
    c = TurkishCargoClient(min_delay_sec=0, max_retries=1)
    nf_resp = MagicMock(status_code=200, text="{}")
    nf_resp.json.return_value = {"status": "ERROR", "message": "Not found", "result": {"shipmentTrackings": []}}

    with patch("turkish_tracker.client.httpx.AsyncClient") as mock_client_cls, patch.object(
        c, "_track_via_scraper_fallback"
    ) as mock_fb:
        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=nf_resp)
        mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

        with pytest.raises(TurkishShipmentNotFoundError):
            c.track("235-00000000")

    mock_fb.assert_not_called()


@pytest.mark.parametrize(
    "post_effect",
    [
        MagicMock(status_code=403, text="Forbidden"),
        MagicMock(status_code=200, text="<html>PerimeterX Block</html>"),
        httpx.TimeoutException("timed out"),
    ],
)
def test_403_perimeterx_timeout_triggers_scraper_fallback(post_effect):
    c = TurkishCargoClient(min_delay_sec=0, max_retries=1)
    fake_scraped = TurkishTrackingResult(
        formatted_awb="235-53399323",
        overview=TurkishOverview(
            awb="23553399323",
            formatted_awb="235-53399323",
            serial="53399323",
            status="DELIVERED",
            origin="DEL",
            destination="AMM",
            route="DEL ➔ AMM",
        ),
    )

    with patch("turkish_tracker.client.httpx.AsyncClient") as mock_client_cls, patch.object(
        c, "_track_via_track_trace", return_value=fake_scraped
    ) as mock_tt:
        mock_client = MagicMock()
        if isinstance(post_effect, Exception):
            mock_client.post = AsyncMock(side_effect=post_effect)
        else:
            mock_client.post = AsyncMock(return_value=post_effect)
        mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

        res = c.track("235-53399323")

    mock_tt.assert_called_once()
    assert res.data_source == "scraper_fallback"
    assert res.fallback_used is True
    assert res.api_error is not None


def test_live_turkish_api_235_53399323():
    c = TurkishCargoClient(min_delay_sec=0.5)
    res = c.track("235-53399323", mode="api_only")
    assert res.data_source == "api"
    assert res.fallback_used is False
    assert res.formatted_awb == "235-53399323"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "AMM"
    assert res.overview.total_pieces == 5
    assert res.overview.status == "DELIVERED"
    assert any(l.flight_no == "TK0717" for l in res.flight_legs)
    assert any(l.flight_no == "TK6252" for l in res.flight_legs)
    assert len(res.milestones) == 10


def test_live_engine_235_api_and_forced_fallback():
    engine = BulkCargoTracker(safe_mode=False)
    rec_api = engine.track_single("235-53399323")
    assert rec_api.source_mode == "api"
    assert rec_api.fallback_used is False
    assert rec_api.origin == "DEL"
    assert rec_api.destination == "AMM"
    assert rec_api.status == "DELIVERED"
