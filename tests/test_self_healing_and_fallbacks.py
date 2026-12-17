import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.ledger import MasterLedgerManager
from bulk_tracker.models import UnifiedTrackingRecord
from bulk_tracker.safe_runner import SafeChunkedTracker
from cargoflash_tracker.client import CargoFlashClient
from emirates_tracker.client import EmiratesAuthenticationError
from parcels_tracker.models import ParcelsOverview, ParcelsStateEvent, ParcelsTrackingResult


def _mock_parcels_result(awb: str = "176-69428844") -> ParcelsTrackingResult:
    return ParcelsTrackingResult(
        tracking_number=awb.replace("-", ""),
        formatted_tracking_number=awb,
        overview=ParcelsOverview(
            tracking_number=awb.replace("-", ""),
            formatted_tracking_number=awb,
            primary_carrier="Emirates SkyCargo",
            latest_status="Departed from DXB",
            latest_location="DXB",
            origin_location="DXB",
            destination_location="DEL",
            days_in_transit="1",
            couriers=["Emirates SkyCargo"],
        ),
        couriers=[],
        states=[
            ParcelsStateEvent(
                date="2026-12-12 10:00",
                status="Departed from DXB",
                location="DXB",
                carrier_name="Emirates SkyCargo",
            )
        ],
        attributes=[],
    )


def test_cargoflash_403_triggers_stealth_browser_fallback():
    client = CargoFlashClient()
    payload = json.dumps({
        "Table0": [{
            "AWBNumber": "59068973",
            "Origin": "CAI",
            "Destination": "DEL",
            "Pieces": "2",
            "Weight": "120.5",
            "LatestStatus": "DEP",
            "FlightNo": "MS973",
            "FlightDate": "2026-12-12",
        }],
        "Table1": [],
    })

    with patch("urllib.request.urlopen", side_effect=RuntimeError("HTTP Error 403: Forbidden")), \
         patch.object(client, "_fetch_via_stealth_browser", return_value=payload) as mock_browser:
        res = client.track("077-59068973")

    mock_browser.assert_called_once()
    assert res.overview.origin == "CAI"
    assert res.overview.destination == "DEL"


def test_engine_falls_back_to_parcelsapp_on_emirates_disabled_user():
    engine = BulkCargoTracker(max_global_workers=1, max_domain_workers=1, safe_mode=False)
    engine.clients["176"] = MagicMock()
    engine.clients["176"].track.side_effect = EmiratesAuthenticationError(
        'Failed to obtain guest token (HTTP 401): {"error":"unauthorized","error_description":"User is disabled"}'
    )
    engine.clients["125"] = MagicMock()
    engine.clients["125"].track.return_value = _mock_parcels_result("176-69428844")

    rec = engine.track_single("176-69428844")
    assert rec.status in ("IN_TRANSIT", "DEPARTED", "BOOKED", "DELIVERED")
    assert rec.status not in ("ERROR", "UNREACHABLE")
    engine.clients["125"].track.assert_called_once_with("176-69428844")


def test_engine_falls_back_to_parcelsapp_on_generic_carrier_timeout():
    engine = BulkCargoTracker(max_global_workers=1, max_domain_workers=1, safe_mode=False)
    engine.clients["098"] = MagicMock()
    engine.clients["098"].track.side_effect = RuntimeError("Read timed out. (read timeout=15)")
    engine.clients["125"] = MagicMock()
    engine.clients["125"].track.return_value = _mock_parcels_result("098-32540535")

    rec = engine.track_single("098-32540535", max_retries=1)
    assert rec.status not in ("ERROR", "UNREACHABLE")
    engine.clients["125"].track.assert_called_once_with("098-32540535")


def test_ledger_preserves_active_status_on_transient_error(tmp_path):
    db_file = tmp_path / "test_ledger.db"
    ledger = MasterLedgerManager(str(db_file))

    good_rec = UnifiedTrackingRecord(
        awb="176-69428844",
        raw_input="176-69428844",
        awb_clean="17669428844",
        carrier_prefix="176",
        carrier_name="Emirates SkyCargo",
        carrier_code="EK",
        flight_number="EK512",
        origin="DXB",
        destination="DEL",
        status="IN_TRANSIT",
        status_detail="Departed from DXB",
        latest_activity="Departed from DXB",
        latest_location="DXB",
        execution_time_sec=0.5,
    )
    ledger.upsert_record(good_rec)

    err_rec = UnifiedTrackingRecord(
        awb="176-69428844",
        raw_input="176-69428844",
        awb_clean="17669428844",
        carrier_prefix="176",
        carrier_name="Emirates SkyCargo",
        carrier_code="EK",
        status="ERROR",
        status_detail="HTTP 403 Forbidden",
        latest_activity="HTTP 403 Forbidden",
        execution_time_sec=0.2,
    )
    ledger.upsert_record(err_rec)

    with sqlite3.connect(str(db_file)) as conn:
        row = conn.execute(
            "SELECT status, flight_code, source, destination FROM master_awb_ledger WHERE awb_clean = '17669428844'"
        ).fetchone()
    assert row[0] == "IN_TRANSIT"
    assert row[2:] == ("DXB", "DEL")


def test_self_heal_recovers_failing_awb_without_fake_data(tmp_path):
    db_file = tmp_path / "heal_ledger.db"
    ledger = MasterLedgerManager(str(db_file))

    err_rec = UnifiedTrackingRecord(
        awb="176-69428844",
        raw_input="176-69428844",
        awb_clean="17669428844",
        carrier_prefix="176",
        carrier_name="Emirates SkyCargo",
        carrier_code="EK",
        status="ERROR",
        status_detail="Failed to obtain guest token (HTTP 401)",
        latest_activity="Failed to obtain guest token (HTTP 401)",
        execution_time_sec=0.2,
    )
    ledger.upsert_record(err_rec)

    healer = SafeChunkedTracker(ledger)
    healed_rec = UnifiedTrackingRecord(
        awb="176-69428844",
        raw_input="176-69428844",
        awb_clean="17669428844",
        carrier_prefix="176",
        carrier_name="Emirates SkyCargo",
        carrier_code="EK",
        source="DXB",
        destination="DEL",
        status="IN_TRANSIT",
        status_detail="Departed DXB",
        latest_activity="Departed DXB",
        execution_time_sec=0.4,
    )
    mock_tracker = MagicMock()
    mock_tracker.track_batch.return_value = SimpleNamespace(records=[healed_rec])

    with patch("bulk_tracker.safe_runner.BulkCargoTracker", return_value=mock_tracker):
        res = healer.self_heal_failing_awbs(max_awbs=5)

    assert res["recovered"] == 1
    assert res["still_failing"] == 0
    assert ledger.get_carrier_fetch_problems() == []
