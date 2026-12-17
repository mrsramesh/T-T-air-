import pytest

from ethiopian_tracker import EthiopianCargoClient, EthiopianShipmentNotFoundError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_HTML = """
<html><body>
<h2>AWB No : 63859375</h2>
<h2>Flight Schedule</h2>
<div class="card flight-card shadow-sm">
  <div class="flight-info-row">
    <div>
      <div class="route-text">DEL <span class="mx-2">→</span> ADD</div>
      <div class="flight-meta">ET689 • 2026-12-07</div>
    </div>
    <div><span class="status-badge badge-delivered">Delivered</span></div>
  </div>
</div>
<div class="card flight-card shadow-sm">
  <div class="flight-info-row">
    <div>
      <div class="route-text">ADD <span class="mx-2">→</span> EBB</div>
      <div class="flight-meta">ET334 • 2026-12-10</div>
    </div>
    <div><span class="status-badge badge-delivered">Delivered</span></div>
  </div>
</div>
<h2>Shipment History</h2>
</body></html>
"""

SAMPLE_TEXT = """
AWB No : 63859375
Origin
DEL
Destination
EBB
Pieces
540 Pcs
Weight
5566.0 Kg
Flight Schedule
DEL → ADD
ET689 • 2026-12-07
DELIVERED
ADD → EBB
ET334 • 2026-12-10
DELIVERED
Shipment History
Delivered
540/540 Pcs | 18.18 m 3 | 5566.0 Kg | from ADD to EBB
10-Dec-26 16:07:00
Received From Shipper
540/540 Pcs | 18.18 m 3 | 5566.0 Kg | from DEL to ADD
04-Dec-26 08:21:00
About Us
"""


def test_ethiopian_normalize_awb_formats():
    for raw in ("071-63859375", "071 63859375", "07163859375", "63859375", "071-6385-9375"):
        prefix, serial, formatted, full_digits = EthiopianCargoClient.normalize_awb(raw)
        assert prefix == "071"
        assert serial == "63859375"
        assert formatted == "071-63859375"
        assert full_digits == "07163859375"


def test_ethiopian_carrier_detection_and_registry():
    assert detect_carrier("071-63859375") == "ethiopian"
    assert detect_carrier("07163859375") == "ethiopian"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("071-63859375")
    assert prefix == "071"
    assert "Ethiopian" in name
    assert code == "ET"
    assert supported is True


def test_ethiopian_parse_and_normalize():
    client = EthiopianCargoClient()
    res = client._parse_html_and_text(SAMPLE_HTML, SAMPLE_TEXT, "071-63859375")
    assert res.formatted_awb == "071-63859375"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "EBB"
    assert res.overview.pieces == 540
    assert res.overview.gross_weight == "5566.0 kg"
    assert len(res.flights) == 2
    assert res.flights[0].flight_no == "ET689"
    assert res.flights[1].flight_no == "ET334"
    assert len(res.milestones) == 2
    assert res.milestones[0].code == "DLV"
    assert res.milestones[0].is_latest is True

    unified = CarrierDataNormalizer.normalize_ethiopian(res, "071-63859375", 1.1)
    assert unified.carrier_prefix == "071"
    assert unified.carrier_code == "ET"
    assert unified.status == "DELIVERED"
    assert unified.origin == "DEL"
    assert unified.destination == "EBB"
    assert unified.pieces == 540
    assert "ET689" in unified.flight_details
    assert "ET334" in unified.flight_details


def test_ethiopian_not_found_error():
    client = EthiopianCargoClient()
    with pytest.raises(EthiopianShipmentNotFoundError):
        client._parse_html_and_text(
            "<html><body></body></html>",
            "No cargo tracking details found. Please make sure the AWB number is correct.",
            "071-99999999",
        )
