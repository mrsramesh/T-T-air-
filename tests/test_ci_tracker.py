"""
Unit tests for China Airlines Cargo (Prefix 297 / CI) tracker.
"""

import base64
import json
import time
from unittest.mock import patch

import httpx
import pytest

from bulk_tracker.extractor import AWBExtractor, CARRIER_PREFIXES
from bulk_tracker.normalizer import CarrierDataNormalizer
from ci_tracker.client import CICargoClient, CIShipmentNotFoundError
from ci_tracker.constants import CI_AUTH_COOKIE_NAME
from server import detect_carrier


def _make_fake_jwt(exp_offset_sec: int = 1800) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"user_id": "ANONYMOUS", "exp": int(time.time()) + exp_offset_sec}).encode()
    ).decode().rstrip("=")
    return f"{header}.{payload}.sig"


SAMPLE_SUMMARY = {
    "data": {
        "GetShipmentsByAwbs": [
            {
                "awb_number": "29777727974",
                "pieces": 64,
                "stated_weight": 928,
                "stated_volume": 5.18,
                "special_handling_code": "GEN,HBS,SPX,BSX",
                "product_name": "",
                "shipment_description": "COW LEATHER GOODS -BAGS",
                "origin_airport_code": "DEL",
                "destination_airport_code": "AMS",
                "milestones": [
                    {"milestone": "ACCEPTED", "status": "done"},
                    {"milestone": "DEPARTED", "status": "done"},
                    {"milestone": "ARRIVED", "status": "done"},
                    {"milestone": "DELIVERED", "status": "to do"},
                ],
                "departure_time": "19-12-2026 09:35:00",
                "arrival_time": "19-12-2026 14:10:00",
                "units_of_measure": {"weight": "K", "volume": "B"},
            }
        ]
    }
}

SAMPLE_ACTIVITY = {
    "data": {
        "GetShipmentActivityByAwb": {
            "items": [
                {
                    "event": "BKD",
                    "pieces": 62,
                    "airport_code": "DEL",
                    "event_time": "18 Dec 2026, 09:31:00",
                    "weight": 852,
                    "weight_unit": "K",
                    "uld_number": None,
                    "last_updated_time": "18 Dec 2026, 09:31:00",
                    "flight": {"flight_carrier_code": "CI", "flight_number": "5539", "flight_date": "2026-12-19", "origin": "DEL", "destination": "AMS"},
                },
                {
                    "event": "ARR",
                    "pieces": 64,
                    "airport_code": "AMS",
                    "event_time": "19 Dec 2026, 14:10:00",
                    "weight": 928,
                    "weight_unit": "K",
                    "uld_number": "PMC93907CI",
                    "last_updated_time": "19 Dec 2026, 17:59:00",
                    "flight": {"flight_carrier_code": "CI", "flight_number": "5539", "flight_date": "2026-12-19", "origin": None, "destination": "AMS"},
                },
                {
                    "event": "DEP",
                    "pieces": 64,
                    "airport_code": "DEL",
                    "event_time": "19 Dec 2026, 09:35:00",
                    "weight": 928,
                    "weight_unit": "K",
                    "uld_number": "PMC93907CI",
                    "last_updated_time": "19 Dec 2026, 09:40:00",
                    "flight": {"flight_carrier_code": "CI", "flight_number": "5539", "flight_date": "2026-12-19", "origin": "DEL", "destination": "AMS"},
                },
            ]
        }
    }
}


def test_ci_normalize_awb():
    assert CICargoClient.normalize_awb("297-77727974") == ("297", "77727974", "297-77727974", "29777727974")
    assert CICargoClient.normalize_awb("29777727974") == ("297", "77727974", "297-77727974", "29777727974")
    assert CICargoClient.normalize_awb("77727974") == ("297", "77727974", "297-77727974", "29777727974")

    with pytest.raises(ValueError):
        CICargoClient.normalize_awb("999-77727974")
    with pytest.raises(ValueError):
        CICargoClient.normalize_awb("297-123")


def test_ci_prefix_297_detection():
    assert "297" in CARRIER_PREFIXES
    assert CARRIER_PREFIXES["297"] == ("China Airlines Cargo (CI)", "CI")
    assert detect_carrier("297-77727974") == "ci"
    assert detect_carrier("29777727974") == "ci"
    extracted = AWBExtractor.extract_from_text("Track 297-77727974 on CI")
    assert "297-77727974" in extracted


@pytest.mark.asyncio
async def test_ci_graphql_and_cookie_refresh_on_401():
    login_calls = 0
    gql_calls = 0
    fresh_jwt = _make_fake_jwt(1800)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_calls, gql_calls
        if request.url.path.endswith("/app/main/"):
            return httpx.Response(200, text="<html></html>", headers={"Set-Cookie": "AWSALB=abc; Path=/"})

        body = json.loads(request.content.decode())
        op = body.get("operationName")
        if op == "loginAsAnonymousUser":
            login_calls += 1
            return httpx.Response(
                200,
                json={"data": {"loginAsAnonymousUser": {"security": {"id_token": fresh_jwt, "exp": int(time.time()) + 1800}}}},
                headers={"Set-Cookie": f"{CI_AUTH_COOKIE_NAME}={fresh_jwt}; Path=/"},
            )

        gql_calls += 1
        # Simulate expired cookie on very first GraphQL call -> 401 -> automatic refresh -> retry succeeds
        if gql_calls == 1:
            return httpx.Response(401, json={"errors": [{"error_code": "admin.user.notloggedIn"}]})

        if op == "GetShipmentsByAwbs":
            return httpx.Response(200, json=SAMPLE_SUMMARY)
        if op == "GetShipmentActivityByAwb":
            return httpx.Response(200, json=SAMPLE_ACTIVITY)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    orig_async_client = httpx.AsyncClient

    def patched_async_client(**kwargs):
        kwargs["transport"] = transport
        return orig_async_client(**kwargs)

    client = CICargoClient()
    # Pre-seed a stale cookie to trigger the 401 refresh path on first GraphQL call
    client._cached_cookies = {CI_AUTH_COOKIE_NAME: _make_fake_jwt(600)}
    client._token_expires_at = time.time() + 600

    with patch("ci_tracker.client.httpx.AsyncClient", side_effect=patched_async_client):
        res = await client.track_async("297-77727974")

    assert login_calls == 1
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "AMS"
    assert res.overview.pieces == 64
    assert res.overview.gross_weight == "928 kg"
    assert res.overview.volume == "5.18 m3"
    assert res.overview.status == "Arrived"
    assert res.milestones[0].event_code == "ARR"
    assert res.milestones[0].is_latest is True
    assert res.flights[0].flight_no == "CI 5539"
    assert res.flights[0].uld_number == "PMC93907CI"

    rec = CarrierDataNormalizer.normalize_ci(res, "297-77727974", 0.35)
    assert rec.carrier_prefix == "297"
    assert rec.carrier_code == "CI"
    assert rec.flight_details == "CI 5539"
    assert rec.pieces == 64


@pytest.mark.asyncio
async def test_ci_not_found_raises():
    fresh_jwt = _make_fake_jwt(1800)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/app/main/"):
            return httpx.Response(200, text="<html></html>")
        body = json.loads(request.content.decode())
        if body.get("operationName") == "loginAsAnonymousUser":
            return httpx.Response(
                200,
                json={"data": {"loginAsAnonymousUser": {"security": {"id_token": fresh_jwt, "exp": int(time.time()) + 1800}}}},
                headers={"Set-Cookie": f"{CI_AUTH_COOKIE_NAME}={fresh_jwt}; Path=/"},
            )
        return httpx.Response(200, json={"data": {"GetShipmentsByAwbs": []}})

    transport = httpx.MockTransport(handler)
    orig_async_client = httpx.AsyncClient

    def patched_async_client(**kwargs):
        kwargs["transport"] = transport
        return orig_async_client(**kwargs)

    client = CICargoClient()
    with patch("ci_tracker.client.httpx.AsyncClient", side_effect=patched_async_client):
        with pytest.raises(CIShipmentNotFoundError):
            await client.track_async("297-99999999")
