"""
Unit tests for Cargo Digital Factory / Pathfinder tracker (46 Airlines).
"""

import base64
import hashlib
import json
from unittest.mock import patch

import httpx
import pytest

from bulk_tracker.extractor import CARRIER_PREFIXES
from bulk_tracker.normalizer import CarrierDataNormalizer
from pathfinder_tracker.altcha import AltchaSolveError, solve_altcha
from pathfinder_tracker.client import PFShipmentNotFoundError, PathfinderClient
from server import detect_carrier


SAMPLE_612_RESPONSE = {
    "awb_info": {
        "prefix": "612",
        "serial": "13167464",
        "origin": "DEL",
        "dest": "SCL",
        "pieces": "34",
        "weight": "600.0",
        "volume": "3.197000000",
        "agent": "00123142",
        "sales_region": "IN7",
    },
    "status_info": [
        {
            "status": "RCF",
            "airport": "SCL",
            "carrier": "TB",
            "event_date": "2026-12-20T06:53:00.000Z",
            "event_date_utc": "2026-12-20T09:53:00.000Z",
            "pieces": "34",
            "weight": "600.0",
            "volume": "3.197000000",
            "uld_number": None,
            "issue_code": "FSU",
            "discrepancy": "",
        },
        {
            "status": "RCS",
            "airport": "DEL",
            "carrier": "TB",
            "event_date": "2026-12-18T10:00:00.000Z",
            "event_date_utc": "2026-12-18T04:30:00.000Z",
            "pieces": "34",
            "weight": "600.0",
            "volume": "3.197000000",
            "uld_number": None,
            "issue_code": "FSU",
            "discrepancy": "",
        },
    ],
    "flights": [
        {"line": 5, "origin": "GRU", "dest": "SCL", "carrier": "LA", "flight_number": "751", "flight_date": "2026-12-20T00:00:00.000Z", "pieces": "34", "weight": "600.0"},
        {"line": 1, "origin": "DEL", "dest": "DOH", "carrier": "QR", "flight_number": "8071", "flight_date": "2026-12-19T00:00:00.000Z", "pieces": "34", "weight": "600.0"},
        {"line": 3, "origin": "MAD", "dest": "GRU", "carrier": "UX", "flight_number": "57", "flight_date": "2026-12-19T00:00:00.000Z", "pieces": "34", "weight": "600.0"},
        {"line": 2, "origin": "DOH", "dest": "MAD", "carrier": "QR", "flight_number": "149", "flight_date": "2026-12-19T00:00:00.000Z", "pieces": "34", "weight": "600.0"},
        {"line": 4, "origin": "GRU", "dest": "SCL", "carrier": "LA", "flight_number": "801", "flight_date": "2026-12-20T00:00:00.000Z", "pieces": "34", "weight": "600.0"},
    ],
    "routes": [
        {"station": "DEL", "rcs": "2026-12-18T10:00:00.000Z", "dep": "2026-12-19T01:00:00.000Z"},
        {"station": "SCL", "rcf": "2026-12-20T06:53:00.000Z"},
    ],
}


def test_solve_altcha_deterministic():
    salt = "testsalt?"
    number = 42
    challenge = hashlib.sha256(f"{salt}{number}".encode()).hexdigest()
    token_b64 = solve_altcha(
        {
            "algorithm": "SHA-256",
            "challenge": challenge,
            "salt": salt,
            "signature": "sig123",
            "maxnumber": 100,
        }
    )
    decoded = json.loads(base64.b64decode(token_b64).decode())
    assert decoded["algorithm"] == "SHA-256"
    assert decoded["challenge"] == challenge
    assert decoded["number"] == 42
    assert decoded["salt"] == salt
    assert decoded["signature"] == "sig123"
    assert decoded["took"] >= 1

    with pytest.raises(AltchaSolveError):
        solve_altcha(
            {
                "algorithm": "SHA-256",
                "challenge": "0" * 64,
                "salt": salt,
                "signature": "sig123",
                "maxnumber": 10,
            }
        )


def test_pathfinder_normalize_awb_and_detection():
    assert PathfinderClient.normalize_awb("612-13167464") == ("612", "13167464", "612-13167464", "61213167464")
    assert PathfinderClient.normalize_awb("61213167464") == ("612", "13167464", "612-13167464", "61213167464")

    with pytest.raises(ValueError):
        PathfinderClient.normalize_awb("612-123")

    assert "612" in CARRIER_PREFIXES
    assert "001" in CARRIER_PREFIXES
    assert detect_carrier("612-13167464") == "pathfinder"
    # Existing dedicated trackers must not be overridden
    assert detect_carrier("131-81789256") == "jl"
    assert detect_carrier("297-77727974") == "ci"


@pytest.mark.asyncio
async def test_pathfinder_parse_612_and_403_retry():
    challenge_calls = 0
    awb_calls = 0
    salt = "pf_salt?"
    expected_n = 17
    challenge_hex = hashlib.sha256(f"{salt}{expected_n}".encode()).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal challenge_calls, awb_calls
        if request.url.path == "/api/tracking/carriers":
            return httpx.Response(200, json={"carriers": [{"prefix": "612", "carrier": "TB"}]})
        if request.url.path == "/api/tracking/altcha-challenge":
            challenge_calls += 1
            return httpx.Response(
                200,
                json={
                    "algorithm": "SHA-256",
                    "challenge": challenge_hex,
                    "salt": salt,
                    "signature": "sig_pf",
                    "maxnumber": 100,
                },
            )
        if request.url.path == "/api/tracking/AWB":
            awb_calls += 1
            assert request.headers.get("x-captcha-provider") == "altcha"
            assert request.headers.get("x-captcha-token")
            if awb_calls == 1:
                return httpx.Response(403, json={"message": "Captcha expired"})
            return httpx.Response(200, json=SAMPLE_612_RESPONSE)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    orig_async_client = httpx.AsyncClient

    def patched_async_client(**kwargs):
        kwargs["transport"] = transport
        return orig_async_client(**kwargs)

    client = PathfinderClient()
    with patch("pathfinder_tracker.client.httpx.AsyncClient", side_effect=patched_async_client):
        res = await client.track_async("612-13167464")

    assert challenge_calls == 2
    assert awb_calls == 2
    assert res.overview.origin == "DEL"
    assert res.overview.dest == "SCL"
    assert res.overview.pieces == 34
    assert res.overview.weight == "600.0 kg"
    assert res.overview.volume == "3.197 m3"
    assert res.milestones[0].event_code == "RCF"
    assert res.milestones[0].airport == "SCL"
    assert [f.line for f in res.flights] == [1, 2, 3, 4, 5]
    assert len(res.routes) == 2

    rec = CarrierDataNormalizer.normalize_pathfinder(res, "612-13167464", 0.5)
    assert rec.carrier_prefix == "612"
    assert rec.carrier_code == "TB"
    assert rec.pieces == 34
    assert rec.weight == "600.0 kg"
    assert rec.volume == "3.197 m3"


@pytest.mark.asyncio
async def test_pathfinder_not_found():
    salt = "pf_nf?"
    challenge_hex = hashlib.sha256(f"{salt}5".encode()).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tracking/carriers":
            return httpx.Response(200, json={"carriers": [{"prefix": "612", "carrier": "TB"}]})
        if request.url.path == "/api/tracking/altcha-challenge":
            return httpx.Response(
                200,
                json={"algorithm": "SHA-256", "challenge": challenge_hex, "salt": salt, "signature": "s", "maxnumber": 50},
            )
        if request.url.path == "/api/tracking/AWB":
            return httpx.Response(200, json={"awb_info": None, "status_info": [], "flights": [], "routes": []})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    orig_async_client = httpx.AsyncClient

    def patched_async_client(**kwargs):
        kwargs["transport"] = transport
        return orig_async_client(**kwargs)

    client = PathfinderClient()
    with patch("pathfinder_tracker.client.httpx.AsyncClient", side_effect=patched_async_client):
        with pytest.raises(PFShipmentNotFoundError):
            await client.track_async("612-99999999")
