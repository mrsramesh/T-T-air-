import json
import pytest

from lot_tracker import LotCargoClient, LotShipmentNotFoundError, LotTrackingError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_LOT_API_RESPONSE = {
    "Cargo": {
        "Awb": {
            "_attributes": {"num": "080-39334374"},
            "AwbOrigin": {"_text": "DEL"},
            "AwbDestination": {"_text": "HAM"},
            "AwbPieces": {"_text": "1"},
            "AwbWeight": {"_text": "789.0"},
            "AwbVolume": {"_text": "1.76"},
            "Routing": {
                "line": [
                    {
                        "_attributes": {"sequence": "1"},
                        "FlightOrigin": {"_text": "DEL"},
                        "FlightDest": {"_text": "WAW"},
                        "FlightNum": {"_text": "LO072"},
                        "FlightDate": {"_text": "13DEC26"},
                        "Alloc": {"_text": "KK"},
                        "Status": {"_text": "RCF"},
                        "Pieces": {"_text": "1"},
                        "Weight": {"_text": "789.0"},
                        "Volume": {"_text": "1.76"},
                        "FlightCat": {"_text": "P"},
                    },
                    {
                        "_attributes": {"sequence": "2"},
                        "FlightOrigin": {"_text": "WAW"},
                        "FlightDest": {"_text": "HAM"},
                        "FlightNum": {"_text": "LO401R"},
                        "FlightDate": {"_text": "13DEC26"},
                        "Alloc": {"_text": "KK"},
                        "Status": {"_text": "RCF"},
                        "Pieces": {"_text": "1"},
                        "Weight": {"_text": "789.0"},
                        "Volume": {"_text": "1.76"},
                        "FlightCat": {"_text": "T"},
                    },
                ]
            },
            "Segments": {
                "Segment": [
                    {
                        "_attributes": {"sequence": "1"},
                        "Origin": {"_text": "DEL"},
                        "Dest": {"_text": "WAW"},
                        "FlightNum": {"_text": "LO072"},
                        "FlightCat": {"_text": "P"},
                        "FlightDate": {"_text": "13DEC26"},
                        "NumPieces": {"_text": "1"},
                        "Weight": {"_text": "789.0"},
                        "Status": {"_text": "Received from shipper"},
                        "EventDate": {"_text": "13DEC26"},
                        "EventTime": {"_text": "20:00"},
                        "StatusCode": {"_text": "RCS"},
                    },
                    {
                        "_attributes": {"sequence": "2"},
                        "Origin": {"_text": "WAW"},
                        "Dest": {"_text": "HAM"},
                        "FlightNum": {},
                        "FlightCat": {},
                        "FlightDate": {"_text": "16DEC26"},
                        "NumPieces": {"_text": "1"},
                        "Weight": {"_text": "789.0"},
                        "Status": {"_text": "Consignee/Agent notified of arrival"},
                        "EventDate": {"_text": "16DEC26"},
                        "EventTime": {"_text": "18:25"},
                        "StatusCode": {"_text": "NFD"},
                    },
                ]
            },
        }
    }
}


def test_lot_normalize_awb_formats():
    for raw in ("080-39334374", "080 39334374", "08039334374", "39334374", "080-3933-4374"):
        prefix, serial, formatted, full_digits = LotCargoClient.normalize_awb(raw)
        assert prefix == "080"
        assert serial == "39334374"
        assert formatted == "080-39334374"
        assert full_digits == "08039334374"


def test_lot_carrier_detection_and_registry():
    assert detect_carrier("080-39334374") == "lot"
    assert detect_carrier("08039334374") == "lot"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("080-39334374")
    assert prefix == "080"
    assert "LOT" in name
    assert code == "LO"
    assert supported is True


def test_lot_parse_and_normalize():
    client = LotCargoClient()
    res = client._parse_api_response(
        {"status": 200, "body": json.dumps(SAMPLE_LOT_API_RESPONSE)},
        "080-39334374",
    )
    assert res.formatted_awb == "080-39334374"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "HAM"
    assert res.overview.pieces == 1
    assert res.overview.gross_weight == "789.0 kg"
    assert len(res.flights) == 2
    assert res.flights[0].flight_no == "LO072"
    assert res.flights[0].transport_mode == "Air"
    assert res.flights[1].flight_no == "LO401R"
    assert res.flights[1].transport_mode == "Truck"
    assert len(res.milestones) == 2
    assert res.milestones[0].code == "NFD"
    assert res.milestones[0].is_latest is True

    unified = CarrierDataNormalizer.normalize_lot(res, "080-39334374", 1.23)
    assert unified.carrier_prefix == "080"
    assert unified.carrier_code == "LO"
    assert unified.origin == "DEL"
    assert unified.destination == "HAM"
    assert unified.pieces == 1
    assert "LO072" in unified.flight_details
    assert "LO401R" in unified.flight_details


def test_lot_not_found_error():
    client = LotCargoClient()
    err_body = {
        "Cargo": {
            "Awb": {
                "_attributes": {"num": "080-99999999"},
                "ErrorMessage": {"_text": "No Tracing Information available for 080-99999999."},
            }
        }
    }
    with pytest.raises(LotShipmentNotFoundError):
        client._parse_api_response({"status": 404, "body": json.dumps(err_body)}, "080-99999999")
