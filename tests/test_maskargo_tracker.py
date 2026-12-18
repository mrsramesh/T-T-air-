import pytest

from maskargo_tracker import MaskargoClient, MaskargoShipmentNotFoundError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_MASKARGO_RESPONSE = {
    "data": {
        "description": "",
        "routing": {
            "origin": {"stationCode": "DEL", "stationName": "Indira Gandhi International Airport"},
            "destStation": {"stationCode": "CAN", "stationName": "Guangzhou Baiyun International Airport"},
            "carrier": "MH",
            "transfer": [{"country": "MY", "station": "KUL", "carrier": "MH"}],
        },
        "pieces": 1,
        "weight": {"value": 46, "unit": "kg"},
        "volume": {"value": 0.23, "unit": "MC"},
        "shipmentId": "232-18751202",
        "status": "CARGO DELIVERED",
        "history": [
            {
                "status": "GOOD MANIFESTED",
                "description": "Goods Manifested in Indira Gandhi International Airport",
                "station": "DEL",
                "pieces": 1,
                "weight": {"value": 46, "unit": "kg"},
                "timestamp": "2026-11-28 11:33:00",
                "flight": {"flightNumber": "MH191, 2026-11-28"},
            },
            {
                "status": "NOTIFIED CUSTOMER",
                "description": "Notified To Customer",
                "station": "CAN",
                "pieces": 1,
                "weight": {"value": 46, "unit": "kg"},
                "timestamp": "2026-12-01 08:14:00",
            },
            {
                "status": "CARGO DELIVERED",
                "description": "Cargo Delivered in Guangzhou Baiyun International Airport",
                "station": "CAN",
                "pieces": 1,
                "weight": {"value": 46, "unit": "kg"},
                "timestamp": "2026-12-01 16:59:00",
            },
        ],
    }
}


def test_maskargo_normalize_awb_formats():
    for raw in ("232-18751202", "232 18751202", "23218751202", "18751202", "232-1875-1202"):
        prefix, serial, formatted, full_digits = MaskargoClient.normalize_awb(raw)
        assert prefix == "232"
        assert serial == "18751202"
        assert formatted == "232-18751202"
        assert full_digits == "23218751202"


def test_maskargo_carrier_detection_and_registry():
    assert detect_carrier("232-18751202") == "maskargo"
    assert detect_carrier("23218751202") == "maskargo"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("232-18751202")
    assert prefix == "232"
    assert "MASkargo" in name
    assert code == "MH"
    assert supported is True


def test_maskargo_parse_and_normalize():
    client = MaskargoClient()
    res = client._parse_api_response(SAMPLE_MASKARGO_RESPONSE, "18751202", "232-18751202", "23218751202")
    assert res.formatted_awb == "232-18751202"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "CAN"
    assert res.overview.stops == ["KUL"]
    assert res.overview.pieces == 1
    assert res.overview.gross_weight == "46 kg"
    assert res.overview.volume == "0.23 MC"
    assert len(res.flights) == 1
    assert res.flights[0].flight_no == "MH191"
    assert len(res.milestones) == 3
    assert res.milestones[0].code == "DLV"
    assert res.milestones[0].is_latest is True

    unified = CarrierDataNormalizer.normalize_maskargo(res, "232-18751202", 0.35)
    assert unified.carrier_prefix == "232"
    assert unified.carrier_code == "MH"
    assert unified.status == "DELIVERED"
    assert unified.origin == "DEL"
    assert unified.destination == "CAN"
    assert "MH191" in unified.flight_details


def test_maskargo_not_found_error():
    client = MaskargoClient()
    with pytest.raises(MaskargoShipmentNotFoundError):
        client._parse_api_response({"data": None}, "99999999", "232-99999999", "23299999999")
