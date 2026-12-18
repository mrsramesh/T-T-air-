import pytest

from finnair_tracker import FinnairCargoClient, FinnairShipmentNotFoundError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_FINNAIR_ORDER = {
    "data": {
        "orderItems": {
            "orderItem": [
                {
                    "productInfo": {
                        "airCapacity": {
                            "documentInfo": {
                                "documentNumber": "91453460",
                                "documentPrefix": "105",
                                "documentType": "AWB",
                            },
                            "origin": {"code": "DEL", "name": "DELHI"},
                            "destination": {"code": "ARN", "name": "STOCKHOLM"},
                            "cargoInfo": {
                                "commodityCode": {"code": "2865", "description": "CARPETS, RUGS"},
                                "quantityInfo": [
                                    {
                                        "piece": 42,
                                        "weight": {"value": 667, "unit": {"code": "K"}},
                                        "volume": {"value": 4.39248, "unit": {"code": "CM"}},
                                    }
                                ],
                            },
                            "product": {"name": "General Cargo"},
                        }
                    },
                    "reference": {"jobReferenceNumber": "3108773"},
                    "fulfillmentInfo": {
                        "serviceInfo": {
                            "milestone": [
                                {
                                    "code": {"code": "DLV", "description": "Delivered to the Consignee"},
                                    "importStatusMessage": "Shipment is Delivered",
                                    "station": {"code": "ARN"},
                                    "statusDate": {"achieved": "2026-12-14 13:26:00"},
                                    "latestMilestone": True,
                                    "statusData": {
                                        "quantity": {"piece": 5, "weight": {"value": 75, "unit": {"code": "K"}}}
                                    },
                                },
                                {
                                    "code": {"code": "RCF", "description": "Received at ARN from Flight No. AY-9061, 14 Dec 2026, HEL-ARN"},
                                    "station": {"code": "ARN"},
                                    "statusDate": {"achieved": "2026-12-14 09:00:00"},
                                    "statusData": {
                                        "quantity": {"piece": 42, "weight": {"value": 667, "unit": {"code": "K"}}}
                                    },
                                },
                                {
                                    "code": {"code": "RCF", "description": "Received at HEL from Flight No. AY-0122, 11 Dec 2026, DEL-HEL"},
                                    "station": {"code": "HEL"},
                                    "statusDate": {"achieved": "2026-12-12 00:04:00"},
                                    "statusData": {
                                        "quantity": {"piece": 42, "weight": {"value": 667, "unit": {"code": "K"}}}
                                    },
                                },
                            ]
                        }
                    },
                }
            ]
        }
    }
}


def test_finnair_normalize_awb_formats():
    for raw in ("105-91453460", "105 91453460", "10591453460", "91453460", "105-9145-3460"):
        prefix, serial, formatted, full_digits = FinnairCargoClient.normalize_awb(raw)
        assert prefix == "105"
        assert serial == "91453460"
        assert formatted == "105-91453460"
        assert full_digits == "10591453460"


def test_finnair_carrier_detection_and_registry():
    assert detect_carrier("105-91453460") == "finnair"
    assert detect_carrier("10591453460") == "finnair"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("105-91453460")
    assert prefix == "105"
    assert "Finnair" in name
    assert code == "AY"
    assert supported is True


def test_finnair_parse_and_normalize():
    client = FinnairCargoClient()
    res = client._parse_order_json(SAMPLE_FINNAIR_ORDER, "105-91453460", "10591453460")
    assert res.formatted_awb == "105-91453460"
    assert res.overview.jrn_no == "3108773"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "ARN"
    assert res.overview.pieces == 42
    assert res.overview.gross_weight == "667 KG"
    assert res.overview.volume == "4.392 CBM"
    assert res.overview.commodity == "CARPETS, RUGS"
    assert len(res.flights) == 2
    assert res.flights[0].flight_no == "AY0122"
    assert res.flights[1].flight_no == "AY9061"
    assert len(res.milestones) == 3
    assert res.milestones[0].code == "DLV"
    assert res.milestones[0].is_latest is True

    unified = CarrierDataNormalizer.normalize_finnair(res, "105-91453460", 4.5)
    assert unified.carrier_prefix == "105"
    assert unified.carrier_code == "AY"
    assert unified.status == "DELIVERED"
    assert unified.origin == "DEL"
    assert unified.destination == "ARN"
    assert "AY0122" in unified.flight_details
    assert "AY9061" in unified.flight_details


def test_finnair_not_found_error():
    client = FinnairCargoClient()
    with pytest.raises(FinnairShipmentNotFoundError):
        client._parse_order_json({"data": {"orderItems": {"orderItem": []}}}, "105-99999999", "10599999999")
