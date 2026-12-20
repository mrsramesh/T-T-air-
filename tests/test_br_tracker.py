"""
Unit tests for EVA Air Cargo (Prefix 695 / BR) tracker.
"""

import json
from unittest.mock import patch

import httpx
import pytest

from br_tracker.client import BRCargoClient, BRShipmentNotFoundError
from bulk_tracker.extractor import AWBExtractor, CARRIER_PREFIXES
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_GET_JSON = {
    "AWBNo": "695-61432475",
    "From": "DEL",
    "To": "MNL",
    "FromName": "NEW Delhi",
    "ToName": "Manila",
    "TotalPieces": 6,
    "TotalWeight": 2006,
    "CurrentStatus": "6P / 2006.0kg arrived on flight BR0261 at 22:49 on 2026/12/05 in MNL",
    "Status": "ARR",
    "FlightInfoList": [
        {
            "FlightNo": "BR0368 ",
            "DepartureDate": "2026/12/02",
            "DepartureTime": "20:10 (Actual)",
            "ArrivalDate": "2026/12/03 00:00",
            "ArrivalTime": "04:35+1 (Actual)",
            "Departure": "DEL",
            "Arrival": "TPE",
            "Pieces": 6,
            "Weight": 2006,
            "Vehicle": "Air",
            "FlightTime": "5h55m",
        },
        {
            "FlightNo": "BR0261 ",
            "DepartureDate": "2026/12/05",
            "DepartureTime": "20:29 (Actual)",
            "ArrivalDate": "2026/12/05 00:00",
            "ArrivalTime": "22:49 (Actual)",
            "Departure": "TPE",
            "Arrival": "MNL",
            "Pieces": 6,
            "Weight": 2006,
            "Vehicle": "Air",
            "FlightTime": "2h20m",
        },
    ],
    "CustomStatusList": [],
}

SAMPLE_QUTR_DETAIL = {
    "DEP": "DEL",
    "ARR": "MNL",
    "Pieces": 6,
    "Weight": 2006,
    "ConsignmentList": [
        {
            "ItineraryList": [
                {
                    "FlightNo": "BR0368 ",
                    "DepartureDate": "2026/12/02",
                    "DepartureTime": "20:10",
                    "ArrivalDate": "2026/12/03",
                    "ArrivalTime": "04:35",
                    "Departure": "DEL",
                    "Arrival": "TPE",
                    "Pieces": 6,
                    "FlightType": "P",
                    "AircraftType": "333",
                    "TransportMode": "A",
                },
                {
                    "FlightNo": "BR0261 ",
                    "DepartureDate": "2026/12/05",
                    "DepartureTime": "20:29",
                    "ArrivalDate": "2026/12/05",
                    "ArrivalTime": "22:49",
                    "Departure": "TPE",
                    "Arrival": "MNL",
                    "Pieces": 6,
                    "FlightType": "P",
                    "AircraftType": "789",
                    "TransportMode": "A",
                },
                None,
            ]
        }
    ],
    "TextList": [
        {"Status": "DLV", "Pieces": 6, "Weight": 0, "EventTime": "2026/12/10 12:47", "GMTEventTime": "2026/12/10 04:47", "Location": "MNL", "FlightNo": ""},
        {"Status": "AWD", "Pieces": 6, "Weight": 2006, "EventTime": "2026/12/07 10:01", "GMTEventTime": "2026/12/07 02:01", "Location": "MNL", "FlightNo": ""},
        {"Status": "RCF", "Pieces": 6, "Weight": 2006, "EventTime": "2026/12/06 00:32", "GMTEventTime": "2026/12/05 16:32", "Location": "MNL", "FlightNo": "BR0261"},
        {"Status": "ARR", "Pieces": 6, "Weight": 2006, "EventTime": "2026/12/05 22:49", "GMTEventTime": "2026/12/05 14:49", "Location": "MNL", "FlightNo": "BR0261"},
        {"Status": "DEP", "Pieces": 6, "Weight": 2006, "EventTime": "2026/12/05 20:29", "GMTEventTime": "2026/12/05 12:29", "Location": "TPE", "FlightNo": "BR0261"},
        {"Status": "BKD", "Pieces": 6, "Weight": 2006, "EventTime": "2026/12/04 14:59", "GMTEventTime": "2026/12/04 06:59", "Location": "TPE", "FlightNo": "BR0261"},
        {"Status": "RCF", "Pieces": 6, "Weight": 2006, "EventTime": "2026/12/03 06:35", "GMTEventTime": "2026/12/02 22:35", "Location": "TPE", "FlightNo": "BR0368"},
        {"Status": "ARR", "Pieces": 6, "Weight": 2006, "EventTime": "2026/12/03 04:35", "GMTEventTime": "2026/12/02 20:35", "Location": "TPE", "FlightNo": "BR0368"},
        {"Status": "DEP", "Pieces": 6, "Weight": 2006, "EventTime": "2026/12/02 20:10", "GMTEventTime": "2026/12/02 14:40", "Location": "DEL", "FlightNo": "BR0368"},
        {"Status": "BKD", "Pieces": 6, "Weight": 2006, "EventTime": "2026/12/02 12:27", "GMTEventTime": "2026/12/02 06:57", "Location": "DEL", "FlightNo": "BR0368"},
        {"Status": "RCS", "Pieces": 6, "Weight": 2006, "EventTime": "2026/12/01 18:44", "GMTEventTime": "2026/12/01 13:14", "Location": "DEL", "FlightNo": ""},
    ],
}

SAMPLE_DETAIL_HTML = f"""
<html><body><script>
var QUTR01DetailData = {json.dumps(SAMPLE_QUTR_DETAIL)};
</script></body></html>
"""


def test_br_normalize_awb():
    assert BRCargoClient.normalize_awb("695-61432475") == ("695", "61432475", "695-61432475", "69561432475")
    assert BRCargoClient.normalize_awb("69561432475") == ("695", "61432475", "695-61432475", "69561432475")
    assert BRCargoClient.normalize_awb("61432475") == ("695", "61432475", "695-61432475", "69561432475")

    with pytest.raises(ValueError):
        BRCargoClient.normalize_awb("999-61432475")
    with pytest.raises(ValueError):
        BRCargoClient.normalize_awb("695-123")


def test_br_prefix_695_detection():
    assert "695" in CARRIER_PREFIXES
    assert CARRIER_PREFIXES["695"] == ("EVA Air Cargo (BR)", "BR")
    assert detect_carrier("695-61432475") == "br"
    assert detect_carrier("69561432475") == "br"
    extracted = AWBExtractor.extract_from_text("Track 695-61432475 on EVA Air")
    assert "695-61432475" in extracted


@pytest.mark.asyncio
async def test_br_warmup_waf_retry_and_merge():
    index_calls = 0
    get_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal index_calls, get_calls
        path = request.url.path
        if path.endswith("/QuickTracking/Index"):
            index_calls += 1
            return httpx.Response(200, text="<html>Index</html>", headers={"Set-Cookie": "ASP.NET_SessionId=xyz; Path=/"})
        if path.endswith("/QuickTracking/QuickTrackingGet"):
            get_calls += 1
            if get_calls == 1:
                return httpx.Response(200, text="<html><body>The requested URL was rejected. Request Rejected.</body></html>")
            return httpx.Response(200, json=SAMPLE_GET_JSON)
        if path.endswith("/QuickTracking/QuickTrackingDetail"):
            return httpx.Response(200, text=SAMPLE_DETAIL_HTML)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    orig_async_client = httpx.AsyncClient

    def patched_async_client(**kwargs):
        kwargs["transport"] = transport
        return orig_async_client(**kwargs)

    client = BRCargoClient()
    with patch("br_tracker.client.httpx.AsyncClient", side_effect=patched_async_client):
        res = await client.track_async("695-61432475")

    assert index_calls == 2  # initial warm-up + 1 re-warm after WAF rejection
    assert get_calls == 2
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "MNL"
    assert res.overview.pieces == 6
    assert res.overview.gross_weight == "2006 kg"
    assert res.overview.status == "Delivered"  # preferred DLV from TextList[0] over ARR
    assert res.overview.latest_station == "MNL"
    assert res.overview.latest_time == "2026/12/10 12:47"

    assert len(res.milestones) == 11
    assert res.milestones[0].event_code == "DLV"
    assert res.milestones[0].is_latest is True
    assert res.milestones[-1].event_code == "RCS"

    assert len(res.flights) == 2
    assert res.flights[0].flight_no == "BR0368"
    assert res.flights[0].aircraft_type == "333"
    assert res.flights[0].flight_time == "5h55m"
    assert res.flights[1].flight_no == "BR0261"
    assert res.flights[1].aircraft_type == "789"
    assert res.flights[1].flight_time == "2h20m"

    rec = CarrierDataNormalizer.normalize_br(res, "695-61432475", 0.6)
    assert rec.status == "DELIVERED"
    assert rec.carrier_prefix == "695"
    assert rec.flight_details == "BR0368, BR0261"


@pytest.mark.asyncio
async def test_br_not_found():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/QuickTracking/Index"):
            return httpx.Response(200, text="<html>Index</html>")
        if path.endswith("/QuickTracking/QuickTrackingGet"):
            return httpx.Response(200, json={"AWBNo": "695-99999999", "From": "", "To": ""})
        if path.endswith("/QuickTracking/QuickTrackingDetail"):
            return httpx.Response(200, text="<html><body>No data found</body></html>")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    orig_async_client = httpx.AsyncClient

    def patched_async_client(**kwargs):
        kwargs["transport"] = transport
        return orig_async_client(**kwargs)

    client = BRCargoClient()
    with patch("br_tracker.client.httpx.AsyncClient", side_effect=patched_async_client):
        with pytest.raises(BRShipmentNotFoundError):
            await client.track_async("695-99999999")
