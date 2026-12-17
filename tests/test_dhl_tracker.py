import pytest

from dhl_tracker import DhlCargoClient, DhlShipmentNotFoundError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_DHL_EVENTS = [
    {
        "mawb": "61565993620",
        "mawbPieces": 32,
        "mawbWeight": 450,
        "customsstatus": "T1",
        "eventDateTimeUtc": "2026-12-16T17:57:00.000+00:00",
        "eventDateTimeLocal": "2026-12-16T23:27:00.000+00:00",
        "eventDTUTC": "16 Dec 2026 17:57",
        "eventDTLocal": "16 Dec 2026 23:27",
        "dhlOrg": "DEL",
        "dhlOrgName": "new delhi",
        "dhlDest": "BCN",
        "dhlDestName": "barcelona",
        "iataMapping": "RCS",
        "eventDescription": "Facility Check In",
        "quantity": 32,
        "eventLocation": "DEL",
        "facility": "3PH",
        "weightUnit": "KG",
        "ppworigin": "DEL",
        "ppwdestination": "XVQ",
    }
]

SAMPLE_DHL_REGISTERED_ONLY = [
    {
        "mawb": "61565993572",
        "mawbPieces": 40,
        "mawbWeight": 702,
        "dhlOrg": "DEL",
        "dhlOrgName": "new delhi",
        "dhlDest": "PHL",
        "dhlDestName": "philadelphia, pa",
        "iataMapping": None,
        "eventDescription": None,
        "weightUnit": "KG",
        "ppworigin": "DEL",
        "ppwdestination": "PHL",
    }
]


def test_dhl_normalize_awb_formats():
    for raw in ("615-65993620", "615 65993620", "61565993620", "65993620", "615-6599-3620"):
        prefix, serial, formatted, full_digits = DhlCargoClient.normalize_awb(raw)
        assert prefix == "615"
        assert serial == "65993620"
        assert formatted == "615-65993620"
        assert full_digits == "61565993620"


def test_dhl_carrier_detection_and_registry():
    assert detect_carrier("615-65993620") == "dhl"
    assert detect_carrier("61565993572") == "dhl"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("615-65993620")
    assert prefix == "615"
    assert "DHL" in name
    assert code == "QY"
    assert supported is True


def test_dhl_parse_and_normalize():
    client = DhlCargoClient()
    res = client._parse_events(SAMPLE_DHL_EVENTS, "615-65993620", "61565993620")
    assert res.formatted_awb == "615-65993620"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "BCN"
    assert res.overview.pieces == 32
    assert res.overview.gross_weight == "450 KG"
    assert res.overview.customs_status == "T1"
    assert len(res.milestones) == 1
    assert res.milestones[0].code == "RCS"
    assert res.milestones[0].facility == "3PH"

    unified = CarrierDataNormalizer.normalize_dhl(res, "615-65993620", 0.45)
    assert unified.carrier_prefix == "615"
    assert unified.carrier_code == "QY"
    assert unified.origin == "DEL"
    assert unified.destination == "BCN"
    assert unified.pieces == 32

    res_reg = client._parse_events(SAMPLE_DHL_REGISTERED_ONLY, "615-65993572", "61565993572")
    assert res_reg.overview.origin == "DEL"
    assert res_reg.overview.destination == "PHL"
    assert res_reg.overview.pieces == 40
    assert res_reg.overview.gross_weight == "702 KG"
    assert res_reg.milestones == []
