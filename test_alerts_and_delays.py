"""
Verification tests for Cargo Discrepancy (Pieces/Weight Loss) & 24h Delay Alerts.
"""
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from bulk_tracker.ledger import MasterLedgerManager
from bulk_tracker.models import UnifiedTrackingRecord


def _make_record(awb="176-11112222", pieces=10, weight="250.0 KG", status="IN_TRANSIT", loc="DXB"):
    return UnifiedTrackingRecord(
        raw_input=awb,
        awb=awb,
        carrier_prefix="176",
        carrier_code="EK",
        carrier_name="Emirates SkyCargo",
        origin="DEL",
        destination="LHR",
        pieces=pieces,
        weight=weight,
        status=status,
        status_detail=status,
        latest_activity=f"Shipment {status} at {loc}",
        latest_location=loc,
    )


def test_discrepancy_and_dismissal():
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        ledger = MasterLedgerManager(Path(tmp.name))

        # 1. Initial tracking -> 0 alerts
        ledger.upsert_record(_make_record(pieces=10, weight="250.0 KG", status="IN_TRANSIT"))
        active = ledger.get_active_alerts()
        assert active["total"] == 0

        # 2. Re-track with dropped pieces & weight -> triggers CARGO_DISCREPANCY
        rec = ledger.upsert_record(_make_record(pieces=8, weight="195.0 KG", status="ARRIVED", loc="DXB"))
        assert rec["discrepancy_flag"] == 1

        active = ledger.get_active_alerts()
        assert active["discrepancy_count"] == 1
        alert = active["alerts"][0]
        assert alert["alert_type"] == "CARGO_DISCREPANCY"
        assert alert["severity"] == "CRITICAL"
        assert alert["details"]["prev_pieces"] == 10
        assert alert["details"]["new_pieces"] == 8

        # 3. Manual dismissal removes it from top banner (alerts)
        #    but persistent_count remains 1 until AWB is DELIVERED!
        assert ledger.dismiss_alert(alert["id"]) is True
        after_dismiss = ledger.get_active_alerts()
        assert after_dismiss["total"] == 0
        assert after_dismiss["persistent_count"] == 1

        # 4. Once shipment is DELIVERED, persistent_count drops to 0
        ledger.upsert_record(_make_record(pieces=8, weight="195.0 KG", status="DELIVERED", loc="LHR"))
        after_deliv = ledger.get_active_alerts()
        assert after_deliv["persistent_count"] == 0


def test_24h_delay_flag_excludes_delivered():
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        ledger = MasterLedgerManager(Path(tmp.name))

        # 1. Stuck active shipment (26h old status_changed_at)
        ledger.upsert_record(_make_record(awb="020-33334444", status="ARRIVED", loc="FRA"))
        old_ts = (datetime.now() - timedelta(hours=26)).strftime("%Y-%m-%d %H:%M:%S")
        with ledger._get_connection() as conn:
            conn.execute(
                "UPDATE master_awb_ledger SET status_changed_at = ? WHERE awb_clean = '02033334444'",
                (old_ts,),
            )
            conn.commit()

        # 2. Delivered shipment (48h old) should NEVER trigger STUCK_24H
        ledger.upsert_record(_make_record(awb="020-55556666", status="DELIVERED", loc="LHR"))
        deliv_ts = (datetime.now() - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
        with ledger._get_connection() as conn:
            conn.execute(
                "UPDATE master_awb_ledger SET status_changed_at = ? WHERE awb_clean = '02055556666'",
                (deliv_ts,),
            )
            conn.commit()

        active = ledger.get_active_alerts()
        assert active["delayed_24h_count"] == 1
        assert active["alerts"][0]["awb_no"] == "020-33334444"
        assert active["alerts"][0]["alert_type"] == "STUCK_24H"

        # 3. Dismiss STUCK_24H banner -> re-evaluating on refresh must NOT bring it back
        alert_id = active["alerts"][0]["id"]
        assert ledger.dismiss_alert(alert_id) is True
        refreshed = ledger.get_active_alerts()
        assert refreshed["total"] == 0
        assert refreshed["persistent_count"] == 1
