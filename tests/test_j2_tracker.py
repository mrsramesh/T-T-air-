import pytest

from j2_tracker import J2CargoClient, J2ShipmentNotFoundError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_J2_RESPONSE = {
    "success": True,
    "errorMessage": None,
    "trackingList": [
        {
            "awb": "771-12500865",
            "origin": "DEL - Delhi Indira Gandhi (IN)",
            "destination": "TAS - Tashkent (UZ)",
            "pieces": "2 pcs",
            "weight": "54.0 Kg",
            "natureGoods": "SODIUM CITRATE",
            "route": "DEL-GYD-TAS",
            "latestSegment": {
                "sequence": 8,
                "airport": "GYD - Baku Heydar Aliyev Bina (AZ)",
                "status": "Departed on flight",
                "timestamp": "08 Dec 2026 - 22:57",
                "statusMsg": "2 pieces 54.0 Kg departed on J2531 08DEC26",
                "flightNumber": "J2531",
            },
            "routingList": [
                {"sequence": 1, "flightOrigin": "DEL", "flightDest": "GYD", "flightNum": "J2058", "flightDate": "07Dec"},
                {"sequence": 2, "flightOrigin": "GYD", "flightDest": "TAS", "flightNum": "J2531", "flightDate": "08Dec"},
            ],
            "segmentList": {
                "DEL": [
                    {
                        "sequence": 1,
                        "airport": "DEL - Delhi Indira Gandhi (IN)",
                        "status": "Booked",
                        "timestamp": "06 Dec 2026 - 21:38",
                        "statusMsg": "2 pieces 54.0 Kg booked on J2058 07DEC26 with status – KK",
                        "flightNumber": "J2058",
                    }
                ],
                "GYD": [
                    {
                        "sequence": 8,
                        "airport": "GYD - Baku Heydar Aliyev Bina (AZ)",
                        "status": "Departed on flight",
                        "timestamp": "08 Dec 2026 - 22:57",
                        "statusMsg": "2 pieces 54.0 Kg departed on J2531 08DEC26",
                        "flightNumber": "J2531",
                    }
                ],
            },
        }
    ],
}


def test_j2_normalize_awb_formats():
    for raw in ("771-12500865", "771 12500865", "77112500865", "12500865", "771-1250-0865"):
        prefix, serial, formatted, full_digits = J2CargoClient.normalize_awb(raw)
        assert prefix == "771"
        assert serial == "12500865"
        assert formatted == "771-12500865"
        assert full_digits == "77112500865"


def test_j2_carrier_detection_and_registry():
    assert detect_carrier("771-12500865") == "j2"
    assert detect_carrier("77112500865") == "j2"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("771-12500865")
    assert prefix == "771"
    assert "J2" in name or "Azerbaijan" in name
    assert code == "J2"
    assert supported is True


def test_j2_parse_and_normalize():
    client = J2CargoClient()
    res = client._parse_api_response(SAMPLE_J2_RESPONSE, "771-12500865")
    assert res.formatted_awb == "771-12500865"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "TAS"
    assert res.overview.pieces == 2
    assert res.overview.gross_weight == "54.0 Kg"
    assert res.overview.nature_of_goods == "SODIUM CITRATE"
    assert len(res.flights) == 2
    assert res.flights[0].flight_no == "J2058"
    assert res.flights[1].flight_no == "J2531"
    assert len(res.milestones) == 2
    assert res.milestones[0].code == "DEP"
    assert res.milestones[0].is_latest is True

    unified = CarrierDataNormalizer.normalize_j2(res, "771-12500865", 1.5)
    assert unified.carrier_prefix == "771"
    assert unified.carrier_code == "J2"
    assert unified.origin == "DEL"
    assert unified.destination == "TAS"
    assert "J2058" in unified.flight_details
    assert "J2531" in unified.flight_details


def test_j2_not_found_error():
    client = J2CargoClient()
    with pytest.raises(J2ShipmentNotFoundError):
        client._parse_api_response({"success": False, "trackingList": None}, "771-99999999")
