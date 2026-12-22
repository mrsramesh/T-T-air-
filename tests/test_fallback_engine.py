"""
Unit tests for Unified API-First + Automatic Scraper Fallback strategy in BulkCargoTracker (engine.py).
Covers Pathfinder (612), EVA Air (695), Lufthansa (020), and Air India (098).
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from airindia_tracker.exceptions import AWBNotFoundException
from br_tracker.client import BRShipmentNotFoundError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.models import UnifiedTrackingRecord
from lufthansa_tracker.exceptions import LufthansaShipmentNotFoundError
from pathfinder_tracker.client import PFShipmentNotFoundError


def _make_scraper_record(awb: str, prefix: str, carrier_name: str) -> UnifiedTrackingRecord:
    return UnifiedTrackingRecord(
        awb=awb,
        raw_input=awb,
        carrier_prefix=prefix,
        carrier_name=carrier_name,
        carrier_code="XX",
        status="IN_TRANSIT",
        status_detail="In transit (scraped)",
        origin="DEL",
        destination="FRA",
        route="DEL ➔ FRA",
        pieces=10,
        weight="100.0 KG",
    )


def _make_lh_result(awb: str = "020-27604802"):
    return SimpleNamespace(
        overview=SimpleNamespace(
            formatted_awb=awb,
            origin=SimpleNamespace(code="DEL"),
            destination=SimpleNamespace(code="SDQ"),
            latest_event="NFD",
            latest_event_description="NFD - Ready for pickup",
            pieces=15,
            gross_weight=217.5,
            weight_unit="KG",
            volume=0.97,
            volume_unit="CBM",
        ),
        flights=[],
        data_source="api",
        fallback_used=False,
        api_error=None,
        model_dump=lambda: {"formatted_awb": awb},
    )


def test_api_succeeds_scraper_never_called():
    engine = BulkCargoTracker(safe_mode=False)
    with patch.object(engine.clients["020"], "track", return_value=_make_lh_result()), patch.object(
        engine, "_run_scraper_fallback"
    ) as mock_fb:
        rec = engine.track_single("020-27604802")

    assert rec.status == "IN_TRANSIT" or rec.status == "ARRIVED"
    assert rec.source_mode == "api"
    assert rec.fallback_used is False
    assert rec.api_error is None
    mock_fb.assert_not_called()


@pytest.mark.parametrize(
    "awb,prefix,exc",
    [
        ("612-13167464", "612", PFShipmentNotFoundError("not found")),
        ("695-61432475", "695", BRShipmentNotFoundError("not found")),
        ("020-00000000", "020", LufthansaShipmentNotFoundError("No shipment found")),
        ("098-00000000", "098", AWBNotFoundException("not found")),
    ],
)
def test_api_not_found_does_not_call_scraper(awb, prefix, exc):
    engine = BulkCargoTracker(safe_mode=False)
    with patch.object(engine.clients[prefix], "track", side_effect=exc), patch.object(
        engine, "_run_scraper_fallback"
    ) as mock_fb:
        rec = engine.track_single(awb)

    assert rec.status == "NOT_FOUND"
    mock_fb.assert_not_called()


@pytest.mark.parametrize(
    "awb,prefix,carrier_name,exc",
    [
        ("612-13167464", "612", "Pathfinder (612)", RuntimeError("HTTP 403 Forbidden")),
        ("695-61432475", "695", "EVA Air Cargo (BR)", httpx.TimeoutException("request timed out")),
        ("098-30244056", "098", "Air India Cargo (AI)", RuntimeError("admin.user.notloggedIn")),
        ("020-27604802", "020", "Lufthansa Cargo (LH)", json.JSONDecodeError("Expecting value", "", 0)),
    ],
)
def test_recoverable_api_errors_trigger_scraper_fallback(awb, prefix, carrier_name, exc):
    engine = BulkCargoTracker(safe_mode=False)
    scraper_rec = _make_scraper_record(awb, prefix, carrier_name)

    with patch.object(engine.clients[prefix], "track", side_effect=exc), patch.object(
        engine, "_try_parcels_fallback", return_value=scraper_rec
    ), patch(
        "bulk_tracker.engine.LufthansaBrowserTracker.scrape_tracking_data",
        return_value=_make_lh_result(awb),
    ):
        rec = engine.track_single(awb)

    assert rec.source_mode == "scraper_fallback"
    assert rec.fallback_used is True
    assert rec.api_error is not None
    assert rec.status != "ERROR"


def test_both_api_and_scraper_fail_does_not_crash_batch():
    engine = BulkCargoTracker(safe_mode=False)

    def _track_side_effect(awb, **kwargs):
        if awb.startswith("020"):
            raise RuntimeError("HTTP 403 blocked")
        return _make_lh_result(awb)

    with patch.object(engine.clients["020"], "track", side_effect=_track_side_effect), patch.object(
        engine.clients["612"], "track", side_effect=httpx.TimeoutException("timeout")
    ), patch(
        "bulk_tracker.engine.LufthansaBrowserTracker.scrape_tracking_data",
        side_effect=RuntimeError("Playwright crashed"),
    ), patch.object(
        engine, "_try_parcels_fallback", return_value=None
    ):
        summary = asyncio.run(engine.track_batch_async(["020-27604802", "612-13167464"], max_concurrency=4))

    assert summary.total_requested == 2
    assert len(summary.records) == 2
    assert all(r.status in ("ERROR", "UNREACHABLE") for r in summary.records)
    assert all(r.fallback_used is True for r in summary.records)
    assert all("API failed" in (r.error_message or "") for r in summary.records)
