import asyncio
import base64
import json
import time
import httpx
import pytest

from fz_tracker import FZCargoClient, FZShipmentNotFoundError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


def _make_jwt(exp_ts: float) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    pld = base64.urlsafe_b64encode(json.dumps({"exp": exp_ts}).encode()).decode().rstrip("=")
    return f"{hdr}.{pld}.sig"


SAMPLE_FZ_SUMMARY = {
    "data": {
        "totalElements": 1,
        "order": [
            {
                "orderItems": {
                    "orderItem": [
                        {
                            "productInfo": {
                                "airCapacity": {
                                    "documentInfo": {"documentNumber": "53801451", "documentPrefix": "141"},
                                    "origin": {"code": "DEL", "name": "DELHI"},
                                    "destination": {"code": "OVB", "name": "NOVOSIBIRSK"},
                                    "cargoInfo": {
                                        "quantityInfo": [
                                            {
                                                "piece": 2,
                                                "weight": {"value": 56, "unit": {"code": "K"}},
                                                "volume": {"value": 0.205082, "unit": {"code": "CM"}},
                                            }
                                        ],
                                        "goodsDescription": "HERBAL EXTRACT",
                                        "cargoReference": "15704694",
                                    },
                                    "product": {"product": {"code": "GCR", "description": "Freight"}},
                                }
                            },
                            "fulfillmentInfo": {
                                "serviceInfo": {
                                    "milestone": [
                                        {
                                            "code": {
                                                "code": "RCF",
                                                "description": "Received at OVB from Flight No. FZ-0963, 10 Dec 2026, DXB-OVB",
                                            },
                                            "station": {"code": "OVB"},
                                            "statusDate": {"achieved": "2026-12-10 13:52:07"},
                                            "latestMilestone": True,
                                            "statusData": {
                                                "itinerary": {
                                                    "boardPoint": {"code": "DXB"},
                                                    "offPoint": {"code": "OVB"},
                                                    "transportInfo": {"carrier": "FZ", "number": "0963"},
                                                    "departureDateTimeLocal": {"schedule": "2026-12-10 01:00"},
                                                },
                                                "quantity": {"piece": 2, "weight": {"value": 56, "unit": {"code": "K"}}},
                                            },
                                        }
                                    ]
                                }
                            },
                        }
                    ]
                }
            }
        ],
    }
}


def test_fz_normalize_awb_formats():
    for raw in ("141-53801451", "141 53801451", "14153801451", "53801451", "141-5380-1451"):
        prefix, serial, formatted, full_digits = FZCargoClient.normalize_awb(raw)
        assert prefix == "141"
        assert serial == "53801451"
        assert formatted == "141-53801451"
        assert full_digits == "14153801451"


def test_fz_carrier_detection_and_registry():
    assert detect_carrier("141-53801451") == "fz"
    assert detect_carrier("14153801451") == "fz"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("141-53801451")
    assert prefix == "141"
    assert "Flydubai" in name
    assert code == "FZ"
    assert supported is True


def test_fz_parse_and_normalize():
    client = FZCargoClient()
    res = client._parse_orders(SAMPLE_FZ_SUMMARY, None, "141-53801451", "14153801451")
    assert res.formatted_awb == "141-53801451"
    assert res.overview.booking_ref == "15704694"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "OVB"
    assert res.overview.pieces == 2
    assert res.overview.gross_weight == "56 KG"
    assert res.overview.volume == "0.205 CBM"
    assert res.overview.goods_description == "HERBAL EXTRACT"
    assert len(res.flights) == 1
    assert res.flights[0].flight_no == "FZ0963"
    assert len(res.milestones) == 1
    assert res.milestones[0].code == "RCF"

    unified = CarrierDataNormalizer.normalize_fz(res, "141-53801451", 0.9)
    assert unified.carrier_prefix == "141"
    assert unified.carrier_code == "FZ"
    assert unified.origin == "DEL"
    assert unified.destination == "OVB"
    assert "FZ0963" in unified.flight_details


def test_fz_not_found_error():
    client = FZCargoClient()
    with pytest.raises(FZShipmentNotFoundError):
        client._parse_orders({"data": {"totalElements": 0, "order": []}}, None, "141-99999999", "14199999999")


def test_fz_auto_token_refresh_on_401():
    calls = {"token": 0, "search": 0}
    fresh_jwt = _make_jwt(time.time() + 1800)

    def handler(request: httpx.Request) -> httpx.Response:
        if "/api/uaa/guest/oauth/token" in str(request.url):
            calls["token"] += 1
            return httpx.Response(200, json={"access_token": fresh_jwt})
        if "/orders/actions/search" in str(request.url):
            calls["search"] += 1
            if calls["search"] == 1:
                return httpx.Response(401, json={"error": "invalid_token"})
            return httpx.Response(200, json=SAMPLE_FZ_SUMMARY)
        return httpx.Response(404, json={})

    client = FZCargoClient()
    client._token = _make_jwt(time.time() + 600)
    client._token_exp = time.time() + 600

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
            return await client._post_search(hc, "14153801451")

    res = asyncio.run(run())
    assert calls["token"] == 1
    assert calls["search"] == 2
    assert res["data"]["totalElements"] == 1
