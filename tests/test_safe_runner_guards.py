from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bulk_tracker.models import UnifiedTrackingRecord
from bulk_tracker.safe_runner import SafeChunkedTracker
from lufthansa_tracker.client import LufthansaCargoClient


def _make_record(awb: str, status: str, detail: str, elapsed: float = 0.5) -> UnifiedTrackingRecord:
    return UnifiedTrackingRecord(
        awb=awb,
        raw_input=awb,
        awb_clean=awb.replace("-", ""),
        carrier_prefix=awb[:3],
        carrier_name="Test Carrier",
        carrier_code="TC",
        status=status,
        status_detail=detail,
        execution_time_sec=elapsed,
    )


def test_safe_runner_aborts_immediately_on_policy_block():
    ledger = MagicMock()
    ledger.prefilter_supported_queue.return_value = {"moved_unsupported": 0}
    ledger.get_fresh_cached_record.return_value = None
    ledger.get_tracking_queue_and_kpis.return_value = {
        "active_queue": [
            {"awb_no": "176-69448190", "awb_clean": "17669448190"},
            {"awb_no": "098-32587354", "awb_clean": "09832587354"},
            {"awb_no": "020-05324524", "awb_clean": "02005324524"},
        ],
        "kpis": {"total_active_queue": 3, "total_unreachable": 0},
    }
    ledger.upsert_record.side_effect = lambda rec: {
        "status": rec.status,
        "status_detail": rec.status_detail,
    }

    runner = SafeChunkedTracker(ledger)
    runner.plan = {"proxy_mode": "off"}

    mock_tracker = MagicMock()
    mock_tracker.track_batch.return_value = SimpleNamespace(
        records=[
            _make_record(
                "176-69448190",
                "ERROR",
                "Failed to obtain guest token (HTTP 403): Request to POST /api/uaa/guest/oauth/token on eskycargo.emirates.com not allowed by policy",
            )
        ]
    )

    with patch("bulk_tracker.safe_runner.BulkCargoTracker", return_value=mock_tracker):
        runner._run_loop(chunk_size=6, min_delay_sec=120, max_delay_sec=420, cooldown_hours=0.0)

    assert runner.current_step == "PAUSED_NETWORK_BLOCKED"
    assert "not allowed by policy" in (runner.progress.get("last_error") or "")
    # Should abort after the very first policy-blocked AWB instead of hammering all 3
    assert mock_tracker.track_batch.call_count == 1


def test_safe_runner_aborts_after_5_consecutive_multi_carrier_403s():
    ledger = MagicMock()
    ledger.get_fresh_cached_record.return_value = None
    awbs = [
        {"awb_no": "098-11111111", "awb_clean": "09811111111"},
        {"awb_no": "020-22222222", "awb_clean": "02022222222"},
        {"awb_no": "312-33333333", "awb_clean": "31233333333"},
        {"awb_no": "077-44444444", "awb_clean": "07744444444"},
        {"awb_no": "176-55555555", "awb_clean": "17655555555"},
        {"awb_no": "229-66666666", "awb_clean": "22966666666"},
    ]
    ledger.get_tracking_queue_and_kpis.return_value = {
        "active_queue": awbs,
        "kpis": {"total_active_queue": len(awbs), "total_unreachable": 0},
    }
    ledger.upsert_record.side_effect = lambda rec: {
        "status": rec.status,
        "status_detail": rec.status_detail,
    }

    runner = SafeChunkedTracker(ledger)
    runner.plan = {"proxy_mode": "off"}

    mock_tracker = MagicMock()
    mock_tracker.track_batch.side_effect = lambda batch: SimpleNamespace(
        records=[_make_record(batch[0], "UNREACHABLE", "403 Client Error: Forbidden")]
    )

    with patch("bulk_tracker.safe_runner.BulkCargoTracker", return_value=mock_tracker):
        runner._run_loop(chunk_size=6, min_delay_sec=120, max_delay_sec=420, cooldown_hours=0.0)

    assert runner.current_step == "PAUSED_NETWORK_BLOCKED"
    assert mock_tracker.track_batch.call_count == 5
    assert "5 consecutive network/403 failures" in (runner.progress.get("last_error") or "")


def test_lufthansa_browser_raises_clear_error_on_navigation_block():
    client = LufthansaCargoClient()
    mock_page = MagicMock()
    mock_page.goto.side_effect = RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED")
    mock_ctx = MagicMock()
    mock_browser = MagicMock()

    cm = MagicMock()
    cm.__enter__.return_value = (mock_page, mock_ctx, mock_browser)
    cm.__exit__.return_value = False

    with patch("bulk_tracker.browser_manager.BrowserManager.launch_stealth_page", return_value=cm):
        with pytest.raises(RuntimeError, match="Lufthansa Cargo portal unreachable in browser"):
            client._fetch_via_stealth_browser("https://example.com", "02012345678", "020-12345678")
