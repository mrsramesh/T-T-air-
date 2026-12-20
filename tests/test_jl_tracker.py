"""
Unit tests for Japan Airlines Cargo (Prefix 131 / JL) tracker.
"""

import pytest
from unittest.mock import AsyncMock, patch

from bulk_tracker.extractor import AWBExtractor, CARRIER_PREFIXES
from bulk_tracker.normalizer import CarrierDataNormalizer
from jl_tracker.client import JLCargoClient, JLShipmentNotFoundError
from server import detect_carrier


SAMPLE_JAL_HTML = """
<!DOCTYPE html>
<html lang="en">
<body>
  <div class="overview">
    <div><h3>Origin</h3><p>DEL</p></div>
    <div><h3>Destination</h3><p>HND</p></div>
    <div><h3>Total Pieces</h3><p>1</p></div>
    <div><h3>Total Weight</h3><p>592.0 KGS</p></div>
    <div><h3>SPC</h3><p>SPX/ECC/EAW</p></div>
  </div>
  <table class="tbl">
    <tr>
      <th colspan="2">Routing Info</th>
      <th>Airport</th>
      <th>Flight</th>
      <th>ULD Number</th>
      <th>Date*</th>
      <th>Time*</th>
    </tr>
    <tr>
      <td><img src="/icon/reserved.gif" alt="Reserved" /></td>
      <th>Reserved</th>
      <td></td>
      <td></td>
      <td></td>
      <td>08DEC</td>
      <td>11:13</td>
    </tr>
    <tr>
      <td><img src="/icon/accepted.gif" alt="Accepted" /></td>
      <th>Accepted</th>
      <td>DEL</td>
      <td></td>
      <td></td>
      <td>09DEC</td>
      <td>22:45</td>
    </tr>
    <tr>
      <td><img src="/icon/airport.gif" alt="Airport" /></td>
      <th>Departed</th>
      <td>DEL</td>
      <td rowspan="2">JL030</td>
      <td rowspan="2">PMC86490JL</td>
      <td>11DEC</td>
      <td>00:30</td>
    </tr>
    <tr>
      <td></td>
      <th>Arrived</th>
      <td>HND</td>
      <td>11DEC</td>
      <td>10:54</td>
    </tr>
    <tr>
      <td><img src="/icon/avail.gif" alt="Shipment Availability" /></td>
      <th>Shipment Availability</th>
      <td>HND</td>
      <td></td>
      <td></td>
      <td></td>
      <td></td>
    </tr>
    <tr>
      <td><img src="/icon/delivered.gif" alt="Delivered" /></td>
      <th>Delivered Shipment has been Delivered.</th>
      <td>HND</td>
      <td>-</td>
      <td>-</td>
      <td>14DEC</td>
      <td>15:48</td>
    </tr>
  </table>
</body>
</html>
"""

NOT_FOUND_HTML = """
<!DOCTYPE html>
<html lang="en">
<body>
  <div class="error">No data found for the specified AWB number.</div>
</body>
</html>
"""


def test_normalize_awb():
    assert JLCargoClient.normalize_awb("131-81789256") == ("131", "81789256", "131-81789256", "13181789256")
    assert JLCargoClient.normalize_awb("13181789256") == ("131", "81789256", "131-81789256", "13181789256")
    assert JLCargoClient.normalize_awb("81789256") == ("131", "81789256", "131-81789256", "13181789256")

    with pytest.raises(ValueError):
        JLCargoClient.normalize_awb("999-81789256")
    with pytest.raises(ValueError):
        JLCargoClient.normalize_awb("131-123")


def test_prefix_131_detection():
    assert "131" in CARRIER_PREFIXES
    assert CARRIER_PREFIXES["131"] == ("Japan Airlines Cargo (JL)", "JL")
    assert detect_carrier("131-81789256") == "jl"
    assert detect_carrier("13181789256") == "jl"
    extracted = AWBExtractor.extract_from_text("Please track 131-81789256 urgently")
    assert "131-81789256" in extracted


def test_parse_html_rowspan_and_overview():
    client = JLCargoClient()
    res = client._parse_html(SAMPLE_JAL_HTML, "131-81789256", "13181789256")

    assert res.carrier == "Japan Airlines Cargo (JL)"
    assert res.carrier_code == "JL"
    assert res.carrier_prefix == "131"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "HND"
    assert res.overview.route == "DEL-HND"
    assert res.overview.pieces == 1
    assert res.overview.gross_weight == "592.0 KGS"
    assert res.overview.spc == "SPX/ECC/EAW"
    assert res.overview.status == "Delivered"
    assert res.overview.latest_station == "HND"
    assert res.overview.latest_time == "14DEC 15:48"

    # Verify rowspan="2" propagated JL030 and PMC86490JL to both Departed and Arrived
    assert len(res.milestones) == 6
    departed = res.milestones[2]
    arrived = res.milestones[3]
    assert departed.status == "Departed"
    assert departed.airport == "DEL"
    assert departed.flight_no == "JL030"
    assert departed.uld_number == "PMC86490JL"

    assert arrived.status == "Arrived"
    assert arrived.airport == "HND"
    assert arrived.flight_no == "JL030"
    assert arrived.uld_number == "PMC86490JL"

    latest = [m for m in res.milestones if m.is_latest]
    assert len(latest) == 1
    assert latest[0].status == "Delivered"
    assert latest[0].airport == "HND"
    assert latest[0].timestamp == "14DEC 15:48"

    assert len(res.flights) == 1
    assert res.flights[0].flight_no == "JL030"
    assert res.flights[0].segment == "DEL-HND"
    assert res.flights[0].uld_number == "PMC86490JL"


def test_parse_html_not_found():
    client = JLCargoClient()
    with pytest.raises(JLShipmentNotFoundError):
        client._parse_html(NOT_FOUND_HTML, "131-99999999", "13199999999")


def test_track_mocked_and_normalizer():
    client = JLCargoClient()
    with patch.object(JLCargoClient, "_fetch_html", new=AsyncMock(return_value=SAMPLE_JAL_HTML)):
        res = client.track("131-81789256")
        rec = CarrierDataNormalizer.normalize_jl(res, "131-81789256", 0.42)
        assert rec.awb == "131-81789256"
        assert rec.carrier_prefix == "131"
        assert rec.carrier_code == "JL"
        assert rec.status == "DELIVERED"
        assert rec.origin == "DEL"
        assert rec.destination == "HND"
        assert rec.pieces == 1
        assert rec.weight == "592.0 KGS"
        assert rec.flight_details == "JL030"
