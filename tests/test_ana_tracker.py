import pytest

from ana_tracker import AnaCargoClient, AnaShipmentNotFoundError
from bulk_tracker.engine import BulkCargoTracker
from bulk_tracker.normalizer import CarrierDataNormalizer
from server import detect_carrier


SAMPLE_ANA_CAPTURED = {
    "shipment": {
        "awb_number": "20586440351",
        "pieces": 1,
        "stated_weight": 8,
        "stated_volume": 0.097,
        "special_handling_code": "SPX,GEN,UGT",
        "product_name": "GEN",
        "shipment_description": "CONSOL",
        "origin_airport_code": "DEL",
        "destination_airport_code": "NRT",
        "departure_time": "05-11-2026 18:53:00",
        "arrival_time": "06-11-2026 13:15:00",
        "transit_stations": {"number_of_flights": 2, "stops": ["HND"]},
        "units_of_measure": {"weight": "K", "volume": "B"},
        "milestones": [
            {"milestone": "ACCEPTED", "status": "done"},
            {"milestone": "DEPARTED", "status": "done"},
            {"milestone": "ARRIVED", "status": "done"},
            {"milestone": "DELIVERED", "status": "done"},
        ],
    },
    "contacts": {
        "shipper_details": {"name": "DIXONS CARGO CONSOLIDATORS PVT LTD"},
        "consignee_details": {"name": "SCORE JAPAN CO LTD"},
    },
    "splits": [
        {
            "split_number": 1,
            "pieces": 1,
            "milestone_status": "Delivered",
            "split_details": [
                {
                    "origin_airport_code": "DEL",
                    "milestone_status": "Departed",
                    "milestone_time": "05-11-2026 18:53:00",
                    "milestone_time_postfix": "A",
                    "pieces": 1,
                    "carrier_code": "NH",
                    "flight_number": "0838",
                },
                {
                    "origin_airport_code": "HND",
                    "milestone_status": "Departed",
                    "milestone_time": "06-11-2026 09:56:00",
                    "milestone_time_postfix": "A",
                    "pieces": 1,
                    "carrier_code": "NH",
                    "flight_number": "8050",
                },
                {
                    "origin_airport_code": "NRT",
                    "milestone_status": "Delivered",
                    "milestone_time": "06-11-2026 13:15:00",
                    "milestone_time_postfix": "A",
                    "pieces": 1,
                    "carrier_code": None,
                    "flight_number": None,
                },
            ],
        }
    ],
}


def test_ana_normalize_awb_formats():
    for raw in ("205-86440351", "205 86440351", "20586440351", "86440351", "205-8644-0351"):
        prefix, serial, formatted, full_digits = AnaCargoClient.normalize_awb(raw)
        assert prefix == "205"
        assert serial == "86440351"
        assert formatted == "205-86440351"
        assert full_digits == "20586440351"


def test_ana_carrier_detection_and_registry():
    assert detect_carrier("205-86440351") == "ana"
    assert detect_carrier("20586440351") == "ana"
    prefix, name, code, supported = BulkCargoTracker.identify_carrier("205-86440351")
    assert prefix == "205"
    assert "ANA" in name
    assert code == "NH"
    assert supported is True


def test_ana_parse_and_normalize():
    client = AnaCargoClient()
    res = client._parse_graphql_data(SAMPLE_ANA_CAPTURED, "205-86440351", "20586440351")
    assert res.formatted_awb == "205-86440351"
    assert res.overview.origin == "DEL"
    assert res.overview.destination == "NRT"
    assert res.overview.stops == ["HND"]
    assert res.overview.pieces == 1
    assert res.overview.gross_weight == "8 KG"
    assert res.overview.volume == "0.097 CBM"
    assert res.overview.consignee_name == "SCORE JAPAN CO LTD"
    assert len(res.flights) == 2
    assert res.flights[0].flight_no == "NH0838"
    assert res.flights[1].flight_no == "NH8050"
    assert len(res.milestones) == 3
    assert res.milestones[0].code == "DLV"
    assert res.milestones[0].is_latest is True

    unified = CarrierDataNormalizer.normalize_ana(res, "205-86440351", 1.8)
    assert unified.carrier_prefix == "205"
    assert unified.carrier_code == "NH"
    assert unified.status == "DELIVERED"
    assert unified.origin == "DEL"
    assert unified.destination == "NRT"
    assert "NH0838" in unified.flight_details
    assert "NH8050" in unified.flight_details


def test_ana_not_found_error():
    client = AnaCargoClient()
    with pytest.raises(AnaShipmentNotFoundError):
        client._parse_graphql_data({"shipment": None, "list": []}, "205-99999999", "20599999999")
