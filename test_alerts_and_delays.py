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


def test_weight_increase_and_scale_noise_do_not_trigger_claim():
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        ledger = MasterLedgerManager(Path(tmp.name))

        # Real case 098-32535440: 168 pcs, 2427.0 kg -> 2461.0 kg (weight INCREASED)
        ledger.upsert_record(_make_record(awb="098-32535440", pieces=168, weight="2427.0 KG", status="ACCEPTED", loc="DEL"))
        rec = ledger.upsert_record(_make_record(awb="098-32535440", pieces=168, weight="2461.0 KG", status="ARRIVED", loc="DXB"))
        assert rec["discrepancy_flag"] == 0
        assert rec["baseline_weight_kg"] == 2461.0
        assert ledger.get_active_alerts()["discrepancy_count"] == 0

        # Minor scale variance with same pieces (5366 -> 5356 kg = 0.19%) -> NO claim
        ledger.upsert_record(_make_record(awb="020-05311541", pieces=40, weight="5366.0 KG", status="ACCEPTED", loc="DEL"))
        rec2 = ledger.upsert_record(_make_record(awb="020-05311541", pieces=40, weight="5356.0 KG", status="ARRIVED", loc="FRA"))
        assert rec2["discrepancy_flag"] == 0
        assert ledger.get_active_alerts()["discrepancy_count"] == 0


def test_booking_to_accepted_handover_and_real_custody_loss():
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        ledger = MasterLedgerManager(Path(tmp.name))

        # Booking estimate vs airline acceptance scale weight -> NO claim, anchors baseline at 767.0
        ledger.upsert_record(_make_record(awb="020-05310200", pieces=20, weight="810.7 KG", status="BOOKED", loc="DEL"))
        rec_acc = ledger.upsert_record(_make_record(awb="020-05310200", pieces=20, weight="767.0 KG", status="ACCEPTED", loc="DEL"))
        assert rec_acc["discrepancy_flag"] == 0
        assert rec_acc["baseline_weight_kg"] == 767.0

        # Real pilferage in transit (same 20 pcs, 767.0 -> 600.0 kg = -21.8%) -> VALID CLAIM
        rec_arr = ledger.upsert_record(_make_record(awb="020-05310200", pieces=20, weight="600.0 KG", status="ARRIVED", loc="FRA"))
        assert rec_arr["discrepancy_flag"] == 1
        active = ledger.get_active_alerts()
        assert active["discrepancy_count"] == 1
        assert active["alerts"][0]["awb_no"] == "020-05310200"


def test_split_shipment_recovery_clears_alert():
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        ledger = MasterLedgerManager(Path(tmp.name))

        ledger.upsert_record(_make_record(awb="098-99990000", pieces=168, weight="2461.0 KG", status="ACCEPTED", loc="DEL"))
        # Partial arrival (110 pcs) triggers alert
        rec_partial = ledger.upsert_record(_make_record(awb="098-99990000", pieces=110, weight="1611.4 KG", status="ARRIVED", loc="DXB"))
        assert rec_partial["discrepancy_flag"] == 1
        assert ledger.get_active_alerts()["discrepancy_count"] == 1

        # Remaining ULD arrives -> 168 pcs, 2461.0 kg -> auto-clears alert
        rec_full = ledger.upsert_record(_make_record(awb="098-99990000", pieces=168, weight="2461.0 KG", status="ARRIVED", loc="DXB"))
        assert rec_full["discrepancy_flag"] == 0
        assert ledger.get_active_alerts()["discrepancy_count"] == 0
        assert ledger.get_active_alerts()["persistent_count"] == 0


def test_stuck_24h_auto_clears_when_shipment_moves_or_errors():
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        ledger = MasterLedgerManager(Path(tmp.name))

        ledger.upsert_record(_make_record(awb="098-11110000", status="ACCEPTED", loc="DEL"))
        old_ts = (datetime.now() - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S")
        with ledger._get_connection() as conn:
            conn.execute(
                "UPDATE master_awb_ledger SET status_changed_at = ? WHERE awb_clean = '09811110000'",
                (old_ts,),
            )
            conn.commit()

        active = ledger.get_active_alerts()
        assert active["delayed_24h_count"] == 1
        assert active["persistent_count"] == 1

        # Shipment moves to ARRIVED -> STUCK_24H must be completely cleared (including persistent_count)
        ledger.upsert_record(_make_record(awb="098-11110000", status="ARRIVED", loc="DXB"))
        after_move = ledger.get_active_alerts()
        assert after_move["delayed_24h_count"] == 0
        assert after_move["persistent_count"] == 0


def test_per_state_sla_and_critical_realert():
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        ledger = MasterLedgerManager(Path(tmp.name))

        # 1. BOOKED (pre-handover, not under airline custody) must NEVER trigger airline delay alert
        ledger.upsert_record(_make_record(awb="932-78989514", status="BOOKED", loc="DEL"))
        ts_120h = (datetime.now() - timedelta(hours=120)).strftime("%Y-%m-%d %H:%M:%S")
        with ledger._get_connection() as conn:
            conn.execute("UPDATE master_awb_ledger SET status_changed_at = ? WHERE awb_clean = '93278989514'", (ts_120h,))
            conn.commit()
        assert ledger.get_active_alerts()["delayed_24h_count"] == 0
        assert ledger.get_active_alerts()["persistent_count"] == 0

        # 2. If status came in as BOOKED/IN_TRANSIT but latest_activity says DLV - Delivered to the Consignee,
        #    it must auto-promote to DELIVERED and never trigger delay
        rec_dlv = _make_record(awb="176-69448175", status="BOOKED", loc="DXB")
        rec_dlv.latest_activity = "DLV - Delivered to the Consignee"
        ledger.upsert_record(rec_dlv)
        saved = ledger.get_record_by_awb("17669448175")
        assert saved["status"] == "DELIVERED"

        # 3. ARRIVED at 30h triggers WARNING (SLA warn 24h, critical 72h), then dismiss it
        ts_30h = (datetime.now() - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S")
        ledger.upsert_record(_make_record(awb="077-59068973", status="ARRIVED", loc="LON"))
        with ledger._get_connection() as conn:
            conn.execute("UPDATE master_awb_ledger SET status_changed_at = ? WHERE awb_clean = '07759068973'", (ts_30h,))
            conn.commit()
        a1 = ledger.get_active_alerts()
        assert a1["delayed_24h_count"] == 1
        assert a1["alerts"][0]["severity"] == "WARNING"
        ledger.dismiss_alert(a1["alerts"][0]["id"])
        assert ledger.get_active_alerts()["total"] == 0

        # 4. When ARRIVED crosses 72h+ (e.g. 90h), it MUST escalate to CRITICAL & re-alert
        ts_90h = (datetime.now() - timedelta(hours=90)).strftime("%Y-%m-%d %H:%M:%S")
        with ledger._get_connection() as conn:
            conn.execute("UPDATE master_awb_ledger SET status_changed_at = ? WHERE awb_clean = '07759068973'", (ts_90h,))
            conn.commit()
        a2 = ledger.get_active_alerts()
        assert a2["delayed_24h_count"] == 1
        assert a2["alerts"][0]["severity"] == "CRITICAL"
        assert a2["alerts"][0]["details"]["is_unusual_delay"] is True
        assert "Contact airline" in a2["alerts"][0]["title"]

        # 5. dismiss_all_alerts clears all top-banner alerts in one call
        cleared = ledger.dismiss_all_alerts()
        assert cleared >= 1
        assert ledger.get_active_alerts()["total"] == 0


