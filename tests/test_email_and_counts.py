from pathlib import Path
from unittest.mock import patch

from bulk_tracker.email_service import EmailNotificationService
from bulk_tracker.ledger import MasterLedgerManager
from bulk_tracker.models import UnifiedTrackingRecord


def test_email_thread_logged_locally_when_auto_send_disabled(tmp_path: Path):
    db_path = tmp_path / "test_ledger.db"
    ledger = MasterLedgerManager(db_path=db_path)
    svc = EmailNotificationService()
    svc.ledger = ledger
    svc.save_config({
        "enabled": False,
        "smtp_host": "smtp.gmail.com",
        "smtp_user": "sender@example.com",
        "smtp_password": "secret",
        "recipient_email": "user@example.com",
    })

    rec = UnifiedTrackingRecord(
        awb="020-12345678",
        raw_input="020-12345678",
        carrier_prefix="020",
        carrier_name="Lufthansa Cargo",
        carrier_code="LH",
        status="IN_TRANSIT",
        status_detail="Departed FRA",
        latest_activity="DEP - Departed FRA",
        flight_details="LH8400",
    )

    with patch("smtplib.SMTP") as mock_smtp:
        svc._notify_worker(rec, prev_data={"status": "BOOKED", "latest_activity": "BKD", "flight_code": ""})
        mock_smtp.assert_not_called()

    history = svc.get_thread_history("02012345678")
    assert len(history) == 1
    assert history[0]["status"] == "SIMULATED"
    assert history[0]["update_type"] == "STATUS_CHANGE"


def test_ledger_summary_stats_and_queue_kpis_consistent(tmp_path: Path):
    db_path = tmp_path / "test_counts.db"
    ledger = MasterLedgerManager(db_path=db_path)
    ledger.upsert_sheet_source(
        url="https://docs.google.com/spreadsheets/d/12345678901234567890/edit",
        label="Test Sheet",
        is_enabled=True,
    )

    records = [
        ("020-10000001", "IN_TRANSIT"),
        ("020-10000002", "DELIVERED"),
        ("020-10000003", "ERROR"),
        ("020-10000004", "SKIPPED"),
        ("020-10000005", "CANCELLED"),
    ]
    for awb, st in records:
        ledger.upsert_record(
            UnifiedTrackingRecord(
                awb=awb,
                raw_input=awb,
                carrier_prefix="020",
                carrier_name="Lufthansa Cargo",
                carrier_code="LH",
                status=st,
                status_detail=st,
            )
        )
        with ledger._get_connection() as conn:
            conn.execute(
                "UPDATE master_awb_ledger SET source_sheet_id = ?, source_sheet_label = ?, added_via = 'sheet' WHERE awb_clean = ?",
                ("12345678901234567890", "Test Sheet", awb.replace("-", "")),
            )
            conn.commit()

    stats = ledger.get_summary_stats()
    queue = ledger.get_tracking_queue_and_kpis()
    kpis = queue["kpis"]

    assert stats["total_records"] == 5
    assert stats["active_on_the_way"] == kpis["total_active_queue"] == 1
    assert stats["delivered"] == kpis["total_delivered"] == 1
    assert stats["quarantined"] == kpis["total_unreachable"] == 3
    assert kpis["per_sheet"][0]["active_count"] == 1
    assert kpis["per_sheet"][0]["delivered_count"] == 1
    assert kpis["per_sheet"][0]["unreachable_count"] == 3


def test_delete_alert_stays_deleted_until_next_tracking_update(tmp_path: Path):
    db_path = tmp_path / "test_alert_delete.db"
    ledger = MasterLedgerManager(db_path=db_path)

    rec = UnifiedTrackingRecord(
        awb="229-17935676",
        raw_input="229-17935676",
        carrier_prefix="229",
        carrier_name="Kuwait Airways",
        carrier_code="KU",
        status="DEPARTED",
        status_detail="Departed on Flight",
        latest_location="DEL",
    )
    ledger.upsert_record(rec)
    # Simulate shipment stuck for 72h
    with ledger._get_connection() as conn:
        conn.execute(
            "UPDATE master_awb_ledger SET status_changed_at = '2020-01-01 00:00:00' WHERE awb_clean = '22917935676'"
        )
        conn.commit()

    active_before = ledger.get_active_alerts()
    assert active_before["persistent_count"] == 1
    alert_id = active_before["persistent_alerts"][0]["id"]

    # Delete alert -> must stay deleted across subsequent get_active_alerts() refreshes
    assert ledger.delete_alert(alert_id) is True
    active_after_delete = ledger.get_active_alerts()
    assert active_after_delete["total"] == 0
    assert active_after_delete["persistent_count"] == 0

    # Next tracking cycle (upsert_record) -> alert must re-appear if issue persists
    ledger.upsert_record(rec)
    active_after_retrack = ledger.get_active_alerts()
    assert active_after_retrack["total"] == 1
    assert active_after_retrack["persistent_count"] == 1

