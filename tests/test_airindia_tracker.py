"""
Unit and live integration tests for airindia_tracker (098).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from airindia_tracker.client import AirIndiaCargoClient
from airindia_tracker.exceptions import (
    AWBNotFoundException,
    InvalidAWBFormatException,
    PortalAPIException,
)


def _mock_resp(status_code: int, json_data=None, headers=None):
    r = MagicMock()
    r.status_code = status_code
    r.headers = headers or {}
    if json_data is not None:
        r.json.return_value = json_data
    return r


def test_normalize_awb_valid_and_invalid_prefix():
    c = AirIndiaCargoClient(min_delay_sec=0)
    assert c.normalize_awb("098-30244056") == "09830244056"
    assert c.normalize_awb("30244056") == "09830244056"

    with pytest.raises(InvalidAWBFormatException):
        c.normalize_awb("176-12345678")

    with pytest.raises(InvalidAWBFormatException):
        c.normalize_awb("12345")


def test_401_and_notloggedin_refresh_token_and_retry():
    c = AirIndiaCargoClient(min_delay_sec=0, max_retries=1)
    c.id_token = "old-token"
    c.token_expiry = 9999999999.0

    login_ok = _mock_resp(
        200,
        {"data": {"loginAsAnonymousUser": {"security": {"id_token": "new-token", "exp": 3600}}}},
    )
    resp_401 = _mock_resp(401)
    resp_ok = _mock_resp(200, {"data": {"GetShipmentsByAwbs": []}})

    with patch.object(c.session, "post", side_effect=[resp_401, login_ok, resp_ok]):
        data = c._execute_query("GetShipmentsByAwbs", "query{}", {"shipmentNumbers": ["09830244056"]})

    assert data == {"GetShipmentsByAwbs": []}
    assert c.id_token == "new-token"


def test_null_graphql_data_is_safe():
    c = AirIndiaCargoClient(min_delay_sec=0, max_retries=1)
    c.id_token = "tok"
    c.token_expiry = 9999999999.0

    resp_null = _mock_resp(200, {"data": {"GetShipmentActivityByAwb": None}})
    with patch.object(c.session, "post", return_value=resp_null):
        events = c.get_activity_view("09830244056")
    assert events == []


def test_429_exhausted_triggers_scraper_fallback():
    c = AirIndiaCargoClient(min_delay_sec=0, max_retries=2, backoff_base_sec=0.01)
    c.id_token = "tok"
    c.token_expiry = 9999999999.0

    resp_429 = _mock_resp(429, headers={"Retry-After": "0.01"})
    fake_parcels_res = SimpleNamespace(
        overview=SimpleNamespace(
            origin="DEL",
            destination="YYZ",
            pieces=43,
            weight=500.0,
            current_status="DELIVERED",
        )
    )

    with patch.object(c.session, "post", return_value=resp_429), patch(
        "parcels_tracker.client.ParcelsTrackerClient.track",
        return_value=fake_parcels_res,
    ):
        res = c.track("098-30244056")

    assert res.data_source == "scraper_fallback"
    assert res.fallback_used is True
    assert "429" in (res.api_error or "")
    assert res.overview.origin_airport_code == "DEL"


def test_not_found_does_not_trigger_scraper_fallback():
    c = AirIndiaCargoClient(min_delay_sec=0, max_retries=1)
    c.id_token = "tok"
    c.token_expiry = 9999999999.0

    with patch.object(c.session, "post", return_value=_mock_resp(200, {"data": {"GetShipmentsByAwbs": []}})), patch.object(
        c, "_track_via_scraper_fallback"
    ) as mock_fb:
        with pytest.raises(AWBNotFoundException):
            c.track("098-00000000")

    mock_fb.assert_not_called()


def test_api_only_mode_disables_fallback():
    c = AirIndiaCargoClient(min_delay_sec=0, max_retries=1, mode="api_only")
    c.id_token = "tok"
    c.token_expiry = 9999999999.0

    with patch.object(c.session, "post", return_value=_mock_resp(503)), patch.object(
        c, "_track_via_scraper_fallback"
    ) as mock_fb:
        with pytest.raises(PortalAPIException):
            c.track("098-30244056")

    mock_fb.assert_not_called()


def test_live_airindia_api_09830244056():
    c = AirIndiaCargoClient(min_delay_sec=0.3)
    res = c.track("098-30244056", mode="api_only")
    assert res.data_source == "api"
    assert res.fallback_used is False
    assert res.formatted_awb == "098-30244056"
    assert res.overview.origin_airport_code == "DEL"
    assert res.overview.destination_airport_code == "YYZ"
    assert res.overview.pieces == 43
    assert res.overview.overall_status == "DELIVERED"
