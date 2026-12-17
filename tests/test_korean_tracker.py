import json
import pytest

from korean_tracker import KoreanCargoClient, KoreanShipmentNotFoundError, KoreanTrackingError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_KOREAN_API_RESPONSE = {
    "payLoad": [
        {
            "awbPrefix": "180",
            "awbDocNo": "66209500",
            "origin": "DEL",
            "destination": "MXP",
            "pieces": 2,
            "routes": ["DEL-MXP"],
            "shipmentStatus": "Cargo Delivered",
            "commodityDetail": {"shipmentDesc": "CONSOLIDATION"},
            "product": "GEN",
            "sccList": ["GEN", "SPX"],
            "wgtDetail": {"quantity": 122.0, "unit": "K"},
            "fltDetails": [
                {
                    "origin": "DEL",
                    "destination": "MXP",
                    "depDate": "16 Dec 2026 09:25",
                    "arrvlDate": "16 Dec 2026 17:05",
                    "estimatedArrvlDate": "16 Dec 2026 16:42",
                    "actualDepDate": "16 Dec 2026 09:09",
                    "actualArrvlDate": "16 Dec 2026 16:48",
                    "pieces": 2,
                    "weight": 122.0,
                    "bookingStatus": "CONFIRMED",
                    "operationStatus": "SCHEDULED",
                    "fltDetail": {
                        "fltNo": "9575",
                        "carCode": "KE",
                        "fltType": "FREIGHTER",
                        "aircraftType": "77X",
                    },
                }
            ],
            "eventDetails": [
                {
                    "eventCode": "RCS",
                    "eventDesc": "Received",
                    "arpCode": "DEL",
                    "eventDate": "15 Dec 2026 23:24",
                    "eventDateUTC": "15 Dec 2026 17:54",
                    "pieces": 2,
                    "weight": 122.0,
                    "serialNo": 3,
                },
                {
                    "eventCode": "DLV",
                    "eventDesc": "Cargo Delivered",
                    "arpCode": "MXP",
                    "eventDate": "17 Dec 2026 13:21",
                    "eventDateUTC": "17 Dec 2026 12:21",
                    "pieces": 2,
                    "weight": 122.0,
                    "serialNo": 30,
                    "fltDetail": {"fltNo": "9575", "carCode": "KE"},
                },
            ],
        }
    ]
}


def test_korean_normalize_awb_formats():
    for raw in ("180-66209500", "180 66209500", "18066209500", "66209500", "180-6620-9500"):
        prefix, serial, formatted, full_digits = KoreanCargoClient.normalize_awb(raw)
        assert prefix == "180"
        assert serial == "66209500"
        assert formatted == "180-66209500"
        assert full_digits == "18066209500"


def test_korean_carrier_detection_and_registry():
    assert detect_carrier("180-66209500") == "korean"
    assert detect_carrier("18066209500") == "korean"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("180-66209500")
    assert prefix == "180"
    assert "Korean" in name
    assert code == "KE"
    assert supported is True


def test_korean_parse_and_normalize():
    client = KoreanCargoClient()
    res = client._parse_api_response(
        {"status": 200, "body": json.dumps(SAMPLE_KOREAN_API_RESPONSE)},
        "180-66209500",
    )
    assert res.formatted_awb == "180-66209500"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "MXP"
    assert res.overview.pieces == 2
    assert res.overview.gross_weight == "122.0 kg"
    assert res.overview.commodity == "CONSOLIDATION"
    assert res.overview.scc_list == ["GEN", "SPX"]
    assert len(res.flights) == 1
    assert res.flights[0].flight_no == "KE9575"
    assert res.flights[0].aircraft_type == "77X"
    assert len(res.milestones) == 2
    assert res.milestones[0].code == "DLV"
    assert res.milestones[0].is_latest is True

    unified = CarrierDataNormalizer.normalize_korean(res, "180-66209500", 1.5)
    assert unified.carrier_prefix == "180"
    assert unified.carrier_code == "KE"
    assert unified.status == "DELIVERED"
    assert unified.origin == "DEL"
    assert unified.destination == "MXP"
    assert unified.pieces == 2
    assert "KE9575" in unified.flight_details


def test_korean_session_expired_and_not_found():
    client = KoreanCargoClient()
    esc401 = {"messages": [{"type": "ERROR", "code": "ESC401", "text": "Session Expired. Please reload the page and proceed."}]}
    with pytest.raises(KoreanTrackingError):
        client._parse_api_response({"status": 200, "body": json.dumps(esc401)}, "180-66209500")

    not_found = {"payLoad": [], "messages": [{"type": "ERROR", "code": "NO_DATA", "text": "No record found."}]}
    with pytest.raises(KoreanShipmentNotFoundError):
        client._parse_api_response({"status": 200, "body": json.dumps(not_found)}, "180-99999999")
