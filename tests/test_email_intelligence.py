"""Tests for HN-One Email Intelligence, Client Replies, Edge Cases, and Airline Claims Engine."""

import pytest
from fastapi.testclient import TestClient

from bulk_tracker.email_intelligence import (
    CARRIER_CONTACTS,
    EmailIntelligenceService,
    classify_message_intent,
    parse_airline_response,
)
from bulk_tracker.ledger import MasterLedgerManager
from server import app


@pytest.fixture
def temp_ledger(tmp_path):
    db_path = tmp_path / "test_claims.db"
    return MasterLedgerManager(db_path=db_path)


def test_verified_carrier_contacts_have_no_dummy_emails():
    # Verified from real HN-One emails
    assert CARRIER_CONTACTS["020"]["email"] == "customer-service@lufthansa-cargo.com"
    assert CARRIER_CONTACTS["176"]["email"] == "SkyCargoSalesDEL@emirates.com"
    assert CARRIER_CONTACTS["065"]["email"] == "cs@suryancargo.com"
    assert CARRIER_CONTACTS["229"]["email"] == "modern.amd@moderncargo.com"
    assert CARRIER_CONTACTS["098"]["email"] == "amita.sehgal@airindia.com"
    assert CARRIER_CONTACTS["077"]["email"] == "callcenter@egyptair.com"
    # Unverified carriers must NOT use guessed/dummy addresses
    assert CARRIER_CONTACTS["157"]["verified"] is False
    assert CARRIER_CONTACTS["157"]["email"] == ""


def test_classify_message_intent_edge_cases():
    c1 = classify_message_intent(
        "Only one shipment (2-ton) reached destination, second shipment (5-ton) is offload today.",
        "098-32539404",
    )
    assert c1["recommended_case_type"] == "SPLIT_PARTIAL_UPLIFT"
    assert "SPLIT_OR_PARTIAL_UPLIFT" in c1["detected_flags"]

    c2 = classify_message_intent(
        "Please send FHL/FWB and HS Code + EORI number for Europe transit.",
        "020-05137860",
    )
    assert c2["recommended_case_type"] == "CUSTOMS_DOCS_HOLD"
    assert "CUSTOMS_OR_EDI_HOLD" in c2["detected_flags"]

    c3 = classify_message_intent(
        "This is an EAW shipment, why is EAP Rs. 1300 charged in this bill?",
        "020-04795232",
    )
    assert c3["recommended_case_type"] == "BILLING_DISPUTE_CCA"
    assert "BILLING_OR_INVOICE" in c3["detected_flags"]

    c4 = classify_message_intent(
        "Your payment is currently on hold until tracking reflects today's date.",
        "098-32539404",
    )
    assert c4["recommended_case_type"] == "HOLD_AND_PAYMENT_RELEASE"


def test_parse_airline_response_approved():
    text = (
        "Dear Jatin, Your claim Ref: CRM:05732875 has been approved for settlement. "
        "Credit Note CN-2026-8841 for INR 45,000 has been issued."
    )
    res = parse_airline_response(text, "020-04637566")
    assert res["outcome"] == "APPROVED"
    assert res["recommended_status"] == "APPROVED"
    assert res["claim_ref"] == "05732875"
    assert "2026-8841" in res["credit_note_no"]
    assert res["extracted_amount"] == 45000.0


def test_parse_airline_response_rebooked_and_gcr():
    rebook = "Shipment was offloaded due to capacity restrictions. Rebooked on next available flight."
    r1 = parse_airline_response(rebook, "020-04637566")
    assert r1["outcome"] == "REBOOKED_RECOVERY"

    gcr = "No claims for GCR service will be entertained."
    r2 = parse_airline_response(gcr, "098-32539404")
    assert r2["outcome"] == "REJECTED_GCR"
    assert r2["recommended_status"] == "REJECTED"


def test_generate_drafts_edge_cases_and_claim_lifecycle(temp_ledger):
    svc = EmailIntelligenceService(ledger_manager=temp_ledger)

    # Auto-detect fallback when message is blank (must NEVER return blank drafts)
    auto_empty = svc.generate_draft_pack({
        "awb_no": "098-32539404",
        "case_type": "AUTO",
    })
    assert auto_empty["case_type"] == "TRACKING_UPDATE"
    assert "098-32539404" in auto_empty["client_draft"]["body_text"]
    assert "098-32539404" in auto_empty["airline_draft"]["body_text"]

    # Auto-detect when only actual_pieces / actual_weight are provided
    auto_wt = svc.generate_draft_pack({
        "awb_no": "176-69448190",
        "case_type": "AUTO",
        "actual_pieces": 8,
        "actual_weight": "195 kg",
    })
    assert auto_wt["case_type"] == "WEIGHT_PC_DIFFERENCE"
    assert "195 kg" in auto_wt["airline_draft"]["body_text"]

    # Auto-detect SPLIT_PARTIAL_UPLIFT
    split_pack = svc.generate_draft_pack({
        "awb_no": "229-17349636",
        "case_type": "AUTO",
        "discrepancy_summary": "KU101 KWI-LHR showing HLD for balance cartons.",
    })
    assert split_pack["case_type"] == "SPLIT_PARTIAL_UPLIFT"
    assert split_pack["carrier_email"] == "modern.amd@moderncargo.com"
    assert "Split Shipment" in split_pack["airline_draft"]["subject"]

    # Customs / EORI / FHL-FWB hold
    customs_pack = svc.generate_draft_pack({
        "awb_no": "020-05137860",
        "case_type": "CUSTOMS_DOCS_HOLD",
        "discrepancy_summary": "EORI number & HS code mandatory for Europe transit.",
    })
    assert "EORI" in customs_pack["client_draft"]["body_text"]
    assert "FHL/FWB" in customs_pack["airline_draft"]["body_text"]

    # Create, Update (Approve), and List Claim Case
    created = svc.create_claim_case({
        "awb_no": "020-04637566",
        "case_type": "AIRLINE_CLAIM",
        "claim_amount": 52000,
        "discrepancy_summary": "2 cartons wet damaged on arrival at LAX",
    })
    assert created["id"] > 0
    assert created["status"] == "OPEN"

    updated = svc.update_claim_case(created["id"], {
        "airline_response_text": "Claim Ref: CLM-9921 approved. Credit Note CN-7712 issued for INR 50000.",
    })
    assert updated["status"] == "APPROVED"
    assert updated["approved_amount"] == 50000.0
    assert "7712" in updated["credit_note_no"]


def test_api_endpoints_read_only_and_classify():
    client = TestClient(app)

    r_play = client.get("/api/v1/email-intelligence/playbook")
    assert r_play.status_code == 200
    assert len(r_play.json()["scenarios"]) == 9

    r_cls = client.post("/api/v1/email-intelligence/classify", json={
        "awb_no": "020-04795232",
        "response_text": "This is an EAW shipment. Why EAP Rs 1300 charged?",
    })
    assert r_cls.status_code == 200
    assert r_cls.json()["recommended_case_type"] == "BILLING_DISPUTE_CCA"

    r_draft = client.post("/api/v1/email-intelligence/draft", json={
        "awb_no": "020-04637566",
        "case_type": "TRACKING_UPDATE",
        "airline_response_text": "Shipment recovered onto today's truck.",
    })
    assert r_draft.status_code == 200
    body = r_draft.json()
    assert "*Quote*" in body["client_draft"]["body_text"]
    assert "*Unquote*" in body["client_draft"]["body_text"]
    assert body["parsed_airline"]["outcome"] == "REBOOKED_RECOVERY"


def test_auto_sync_cases_from_active_alerts(temp_ledger):
    svc = EmailIntelligenceService(ledger_manager=temp_ledger)
    with temp_ledger._get_connection() as conn:
        conn.execute(
            """
            INSERT INTO shipment_alerts (awb_clean, awb_no, carrier_name, alert_type, severity, title, is_dismissed, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, '2026-12-03 10:00:00', '2026-12-03 10:00:00')
            """,
            ("07759482135", "077-59482135", "EgyptAir Cargo", "STUCK_24H", "WARNING", "Stuck >24h at CAI hub"),
        )
        conn.commit()

    res1 = svc.sync_cases_from_active_alerts()
    assert res1["created_count"] == 1

    # Second run must be idempotent (zero duplicates)
    res2 = svc.sync_cases_from_active_alerts()
    assert res2["created_count"] == 0
    assert res2["skipped_existing"] == 1

    cases = svc.list_claim_cases()["cases"]
    assert len(cases) == 1
    assert cases[0]["case_type"] == "DELAY_ESCALATION"
    assert "077-59482135" in cases[0]["airline_draft_subject"]


def test_human_clean_html_and_dynamic_templates(temp_ledger):
    from bulk_tracker.email_service import EmailNotificationService
    from bulk_tracker.models import UnifiedTrackingRecord

    es = EmailNotificationService(ledger_manager=temp_ledger)
    es.save_config({
        "template_style": "human_clean",
        "templates": {"arrived": "Custom Arrived: AWB {awb} reached {destination} safely."},
    })
    rec = UnifiedTrackingRecord(
        awb="020-04637566",
        raw_input="020-04637566",
        carrier_prefix="020",
        carrier_name="Lufthansa Cargo",
        origin="DEL",
        destination="LAX",
        status="ARRIVED",
        latest_activity="Arrived at LAX",
        raw_data={
            "flights": [
                {
                    "flight_number": "LH761",
                    "departure_airport": {"code": "DEL", "name": "Delhi"},
                    "arrival_airport": {"code": "FRA", "name": "Frankfurt"},
                }
            ]
        },
    )
    content = es.generate_email_content(rec, "STATUS_CHANGE", "Status updated to ARRIVED")
    assert "Custom Arrived: AWB 020-04637566 reached LAX safely." in content["body_text"]
    assert "LH761 DEL - FRA" in content["body_text"]
    assert "{'code':" not in content["body_text"]
    assert "AeroTrack Pro" not in content["body_html"]
    assert "Single-Thread Journey Timeline" not in content["body_html"]
