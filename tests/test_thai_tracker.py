import pytest

from thai_tracker import ThaiCargoClient, ThaiShipmentNotFoundError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_THAI_HTML = """
<html><body>
<table>
  <tr>
    <th>Document No.</th><th>Origin</th><th>Dest</th><th>Pieces</th><th>Weight</th><th>Volume</th><th>Nature of Goods</th><th>Product</th><th>SHC Code</th>
  </tr>
  <tr>
    <td>217-11075046</td><td>DEL</td><td>CGK</td><td>10</td><td>1110.00</td><td>19.24</td><td>AUTO PART</td><td>General Freight</td><td></td>
  </tr>
</table>
<table>
  <tr>
    <th>Station</th><th>Status Date</th><th>Status</th><th>Flight Details</th><th>Pieces</th><th>Weight</th>
  </tr>
  <tr>
    <td>DEL</td><td>11 DEC 2026 11:07</td><td>Booking Confirmed</td><td>TG0316, 20 DEC 2026, STD 00:20, DEL-BKK, STA - 20 DEC 2026 - 06:05</td><td>10</td><td>1110.0 K</td>
  </tr>
  <tr>
    <td>DEL</td><td>11 DEC 2026 11:07</td><td>Booking Confirmed</td><td>TG0433, 22 DEC 2026, STD 08:20, BKK-CGK, STA - 22 DEC 2026 - 11:55</td><td>10</td><td>1110.0 K</td>
  </tr>
</table>
</body></html>
"""


def test_thai_normalize_awb_formats():
    for raw in ("217-11075046", "217 11075046", "21711075046", "11075046", "217-1107-5046"):
        prefix, serial, formatted, full_digits = ThaiCargoClient.normalize_awb(raw)
        assert prefix == "217"
        assert serial == "11075046"
        assert formatted == "217-11075046"
        assert full_digits == "21711075046"


def test_thai_carrier_detection_and_registry():
    assert detect_carrier("217-11075046") == "thai"
    assert detect_carrier("21711075046") == "thai"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("217-11075046")
    assert prefix == "217"
    assert "Thai" in name
    assert code == "TG"
    assert supported is True


def test_thai_parse_and_normalize():
    client = ThaiCargoClient()
    res = client._parse_html_and_text(SAMPLE_THAI_HTML, "217-11075046 DEL CGK", "217-11075046")
    assert res.formatted_awb == "217-11075046"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "CGK"
    assert res.overview.pieces == 10
    assert res.overview.gross_weight == "1110.00 kg"
    assert res.overview.volume == "19.24 m³"
    assert res.overview.nature_of_goods == "AUTO PART"
    assert len(res.flights) == 2
    assert res.flights[0].flight_no == "TG0316"
    assert res.flights[1].flight_no == "TG0433"
    assert len(res.milestones) == 2
    assert res.milestones[0].code == "BKD"
    assert res.milestones[0].is_latest is True

    unified = CarrierDataNormalizer.normalize_thai(res, "217-11075046", 2.1)
    assert unified.carrier_prefix == "217"
    assert unified.carrier_code == "TG"
    assert unified.origin == "DEL"
    assert unified.destination == "CGK"
    assert unified.pieces == 10
    assert "TG0316" in unified.flight_details
    assert "TG0433" in unified.flight_details


def test_thai_not_found_error():
    client = ThaiCargoClient()
    with pytest.raises(ThaiShipmentNotFoundError):
        client._parse_html_and_text(
            "<html><body></body></html>",
            "Please check the air waybill or confirmation number and resubmit.",
            "217-99999999",
        )
