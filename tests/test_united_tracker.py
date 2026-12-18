import pytest

from united_tracker import UnitedCargoClient, UnitedShipmentNotFoundError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_UNITED_TEXT = """
Track shipments
DEL
PIT
016-42666433
SHIPMENT DETAILS
Confirmation number:
52740047
QTY:
2
Weight (kg):
507.00
Chargeable Weight (kg) :
507.00
Volume (cbm):
2.11
Service:
EXPRESS FREIGHT
Nature Goods:
CONSOLIDATION
Movement details
DLV
PIT
2 of 2 Delivered
2026-12-09 19:53
-
QTY 2
507 kgs
Received from Flight
2026-12-09 09:46
UA4107T
Flight details
QTY 2
507 kgs
EWR
Departed
2026-12-08 22:00
UA4107T
Flight details
QTY 2
507 kgs
DEL
Departed
2026-12-07 23:57
UA0083
Flight details
QTY 2
507 kgs
Customs
"""


def test_united_normalize_awb_formats():
    for raw in ("016-42666433", "016 42666433", "01642666433", "42666433", "016-4266-6433"):
        prefix, serial, formatted, full_digits = UnitedCargoClient.normalize_awb(raw)
        assert prefix == "016"
        assert serial == "42666433"
        assert formatted == "016-42666433"
        assert full_digits == "01642666433"


def test_united_carrier_detection_and_registry():
    assert detect_carrier("016-42666433") == "united"
    assert detect_carrier("01646127336") == "united"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("016-42666433")
    assert prefix == "016"
    assert "United" in name
    assert code == "UA"
    assert supported is True


def test_united_parse_and_normalize():
    client = UnitedCargoClient()
    res = client._parse_text(SAMPLE_UNITED_TEXT, "016-42666433")
    assert res.formatted_awb == "016-42666433"
    assert res.overview.confirmation_number == "52740047"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "PIT"
    assert res.overview.pieces == 2
    assert res.overview.gross_weight == "507.00 kg"
    assert res.overview.volume == "2.11 cbm"
    assert res.overview.service == "EXPRESS FREIGHT"
    assert res.overview.nature_of_goods == "CONSOLIDATION"
    assert len(res.flights) == 2
    assert res.flights[0].flight_no == "UA0083"
    assert res.flights[1].flight_no == "UA4107T"
    assert len(res.milestones) == 4
    assert res.milestones[0].code == "DLV"
    assert res.milestones[0].is_latest is True

    unified = CarrierDataNormalizer.normalize_united(res, "016-42666433", 2.0)
    assert unified.carrier_prefix == "016"
    assert unified.carrier_code == "UA"
    assert unified.status == "DELIVERED"
    assert unified.origin == "DEL"
    assert unified.destination == "PIT"
    assert "UA0083" in unified.flight_details
    assert "UA4107T" in unified.flight_details


def test_united_not_found_error():
    client = UnitedCargoClient()
    with pytest.raises(UnitedShipmentNotFoundError):
        client._parse_text("Unable to find shipment 016-99999999.", "016-99999999")
