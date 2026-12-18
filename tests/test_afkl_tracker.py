import pytest

from afkl_tracker import AfklCargoClient, AfklShipmentNotFoundError, AfklTrackingError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_AFKL_DOM_TEXT = """
DEL → DAR
DELIVERY OK NOTIFIED 074-48892793
Shipment details
Troypofol Propofol Injection Bp Bp Iv 1wv Shelf (GENE)
General
SHC: SPX, ECP, EAW
79 pcs, 1,452 kg, 3,32 m³
Flight schedule
DEL - AMS KL0872 15 DEC 03:20 - 15 DEC 08:05 79 pieces CONFIRMED
AMS - DAR KL0569 16 DEC 10:00 - 16 DEC 22:50 79 pieces CONFIRMED
Progress details
DEL
ACCEPTED 79 pcs 14 DEC 21:26
DEPARTED 79 pcs 15 DEC 03:41 (KL0872)
AMS
ARRIVAL 79 pcs 15 DEC 09:41 (KL0872)
DEPARTED 79 pcs 16 DEC 10:31 (KL0569)
DAR
ARRIVAL 79 pcs 17 DEC 00:42 (KL0569)
NOTIFIED 79 pcs 17 DEC 00:51
"""


def test_afkl_normalize_awb_formats():
    for raw in ("074-48893154", "074 48893154", "07448893154", "48893154", "074-4889-3154"):
        prefix, serial, formatted, full_digits = AfklCargoClient.normalize_awb(raw)
        assert prefix == "074"
        assert serial == "48893154"
        assert formatted == "074-48893154"
        assert full_digits == "07448893154"


def test_afkl_carrier_detection_and_registry():
    assert detect_carrier("074-48893154") == "afkl"
    assert detect_carrier("07448892793") == "afkl"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("074-48893154")
    assert prefix == "074"
    assert "KLM" in name or "AFKL" in name
    assert code == "KL"
    assert supported is True


def test_afkl_parse_and_normalize():
    client = AfklCargoClient()
    res = client._parse_dom_text(SAMPLE_AFKL_DOM_TEXT, "074-48892793")
    assert res.formatted_awb == "074-48892793"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "DAR"
    assert res.overview.pieces == 79
    assert res.overview.gross_weight == "1452 kg"
    assert res.overview.volume == "3.32 m³"
    assert res.overview.shc == "SPX, ECP, EAW"
    assert len(res.flights) == 2
    assert res.flights[0].flight_no == "KL0872"
    assert res.flights[1].flight_no == "KL0569"
    assert len(res.milestones) == 6
    assert res.milestones[0].code == "NFD"
    assert res.milestones[0].station == "DAR"
    assert res.milestones[0].is_latest is True

    unified = CarrierDataNormalizer.normalize_afkl(res, "074-48892793", 1.5)
    assert unified.carrier_prefix == "074"
    assert unified.carrier_code == "KL"
    assert unified.origin == "DEL"
    assert unified.destination == "DAR"
    assert unified.pieces == 79
    assert "KL0872" in unified.flight_details
    assert "KL0569" in unified.flight_details


def test_afkl_not_found_and_protected():
    client = AfklCargoClient()
    with pytest.raises(AfklShipmentNotFoundError):
        client._parse_dom_text("Shipment not found for 074-99999999", "074-99999999")
    with pytest.raises(AfklTrackingError):
        client._parse_dom_text("Loading...", "074-48893154")
