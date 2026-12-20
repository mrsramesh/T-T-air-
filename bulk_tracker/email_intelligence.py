"""
HN-One Email Intelligence, Client Reply & Airline Claims Engine.

Trained strictly on verified operational patterns from HN-One Freight Private Limited's
real Sent & Inbox threads (info@hnonefreight.com) — zero dummy/placeholder carrier data:
  1. TRACKING_UPDATE         - Routine milestone, chasing reply, *Quote*/*Unquote* relay
  2. DELAY_ESCALATION        - Flight date change, non-departure, offloading clarification
  3. WEIGHT_PC_DIFFERENCE    - Post-TD weight/dims amendment & carrier vs booked mismatch
  4. SPLIT_PARTIAL_UPLIFT    - Part-shipment arrived while remaining pcs/tonnage offloaded/held
  5. HOLD_AND_PAYMENT_RELEASE- Payment hold pending tracking / dual-AWB hold / 48h cancel rule
  6. CUSTOMS_DOCS_HOLD       - Mandatory EORI/HS Code, FHL/FWB, RFS docs, Commercial Invoice
  7. BILLING_DISPUTE_CCA     - EAW/EAP fee dispute, Debit/Tax/Proforma Invoice, 3-4 day window
  8. AIRLINE_CLAIM           - Preliminary Notice & Liability Claim (Montreal 14d/21d)
  9. AIRLINE_APPROVAL_REPLY  - Airline response parser (Approval, Credit Note, Rebook, GCR)
"""

from __future__ import annotations

import html as html_lib
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger("bulk_tracker.email_intelligence")

# Only verified emails observed in real HN-One threads are populated;
# unverified carriers keep email="" so no dummy/guessed addresses are ever used.
CARRIER_CONTACTS: Dict[str, Dict[str, Any]] = {
    "020": {
        "carrier": "Lufthansa Cargo",
        "email": "customer-service@lufthansa-cargo.com",
        "claims_team": "LH Cargo Customer Solutions Team",
        "portal": "https://www.lufthansa-cargo.com",
        "verified": True,
    },
    "176": {
        "carrier": "Emirates SkyCargo",
        "email": "SkyCargoSalesDEL@emirates.com",
        "claims_team": "Emirates SkyCargo Sales & Reservations",
        "portal": "https://www.skycargo.com",
        "verified": True,
    },
    "703": {
        "carrier": "flynas Cargo (Aerosail GSSA)",
        "email": "neha.sharma@aerosailgssaindia.com",
        "claims_team": "Aerosail GSSA Cargo Desk",
        "portal": "https://www.flynas.com",
        "verified": True,
    },
    "065": {
        "carrier": "Saudia Cargo (Suryan Desk)",
        "email": "cs@suryancargo.com",
        "claims_team": "Suryan / Saudia Cargo Desk",
        "portal": "https://www.saudiacargo.com",
        "verified": True,
    },
    "229": {
        "carrier": "Kuwait Airways Cargo (Modern AMD Desk)",
        "email": "modern.amd@moderncargo.com",
        "claims_team": "Modern / Kuwait Airways Cargo Desk",
        "portal": "https://www.kuwaitairways.com",
        "verified": True,
    },
    "125": {
        "carrier": "British Airways Cargo (Logitrust Desk)",
        "email": "cs4@logitrust.in",
        "claims_team": "Logitrust / BA Cargo Desk",
        "portal": "https://www.iagcargo.com",
        "verified": True,
    },
    "098": {"carrier": "Air India Cargo", "email": "amita.sehgal@airindia.com", "claims_team": "Air India Cargo Desk", "portal": "https://www.airindia.com", "verified": True},
    "157": {"carrier": "Qatar Airways Cargo", "email": "", "claims_team": "Qatar Airways Cargo Desk", "portal": "https://www.qrcargo.com", "verified": False},
    "235": {"carrier": "Turkish Cargo", "email": "", "claims_team": "Turkish Cargo Desk", "portal": "https://www.turkishcargo.com", "verified": False},
    "932": {"carrier": "Virgin Atlantic Cargo", "email": "", "claims_team": "Virgin Atlantic Cargo Desk", "portal": "https://www.virginatlanticcargo.com", "verified": False},
    "607": {"carrier": "Etihad Cargo", "email": "", "claims_team": "Etihad Cargo Desk", "portal": "https://www.etihadcargo.com", "verified": False},
    "312": {"carrier": "IndiGo CarGo", "email": "", "claims_team": "IndiGo CarGo Desk", "portal": "https://www.goindigo.in", "verified": False},
    "077": {"carrier": "EgyptAir Cargo", "email": "callcenter@egyptair.com", "claims_team": "EgyptAir Cargo & Cairo T3 Desk", "portal": "https://www.egyptair.com", "verified": True},
    "080": {"carrier": "LOT Polish Airlines Cargo", "email": "", "claims_team": "LOT Cargo Desk", "portal": "https://cargo-tracking.lot.com", "verified": False},
    "180": {"carrier": "Korean Air Cargo", "email": "", "claims_team": "Korean Air Cargo Desk", "portal": "https://cargo.koreanair.com/en/tracking", "verified": False},
    "071": {"carrier": "Ethiopian Airlines Cargo", "email": "", "claims_team": "Ethiopian Cargo Desk", "portal": "https://cargo.ethiopianairlines.com/my-cargo/track-your-shipment/Index/", "verified": False},
    "615": {"carrier": "DHL Aviation Cargo", "email": "", "claims_team": "DHL Aviation Cargo Desk", "portal": "https://aviationcargo.dhl.com/track/", "verified": False},
    "205": {"carrier": "ANA Cargo", "email": "", "claims_team": "ANA Cargo Desk", "portal": "https://www.anacargo.jp/en/int/", "verified": False},
    "105": {"carrier": "Finnair Cargo", "email": "", "claims_team": "Finnair Cargo Desk", "portal": "https://cargo.finnair.com/api/offerandorder/", "verified": False},
    "016": {"carrier": "United Cargo", "email": "", "claims_team": "United Cargo Desk", "portal": "https://www.unitedcargo.com/en/us/track/awb/", "verified": False},
    "232": {"carrier": "MASkargo", "email": "", "claims_team": "MASkargo Desk", "portal": "https://www.maskargo.com/en/shipment-tracking.html", "verified": False},
    "074": {"carrier": "KLM / AFKL Cargo", "email": "", "claims_team": "AFKL Cargo Desk", "portal": "https://www.afklcargo.com/mycargo/shipment/detail/", "verified": False},
    "217": {"carrier": "Thai Airways Cargo", "email": "", "claims_team": "Thai Cargo Desk", "portal": "https://chorus.thaicargo.com/skychain/app", "verified": False},
    "771": {"carrier": "Azerbaijan Airlines Cargo", "email": "", "claims_team": "J2 Cargo Desk", "portal": "https://track.champ.aero/J2", "verified": False},
    "141": {"carrier": "Flydubai Cargo", "email": "", "claims_team": "Flydubai Cargo Desk", "portal": "https://prdonofz.accelya.io/app/offerandorder/", "verified": False},
    "131": {"carrier": "Japan Airlines Cargo", "email": "", "claims_team": "JAL Cargo Desk", "portal": "https://www.cargoweb2.jal.co.jp/JalCargoWeb/en/intlTracing.do", "verified": False},
    "297": {"carrier": "China Airlines Cargo", "email": "", "claims_team": "China Airlines Cargo Desk", "portal": "https://icargowebportal.china-airlines.com/icargoneoportal/app/main/", "verified": False},
    "695": {"carrier": "EVA Air Cargo", "email": "", "claims_team": "EVA Air Cargo Desk", "portal": "https://www.brcargo.com/NEC_WEB/Tracking/QuickTracking/Index", "verified": False},
}

from pathfinder_tracker.constants import PATHFINDER_DEFAULT_CARRIERS as _PF_CARRIERS, PF_BASE_URL as _PF_URL
for _pf_prefix, (_pf_name, _) in _PF_CARRIERS.items():
    CARRIER_CONTACTS.setdefault(
        _pf_prefix,
        {
            "carrier": _pf_name,
            "email": "",
            "claims_team": f"{_pf_name} Desk",
            "portal": _PF_URL,
            "verified": False,
        },
    )

LEARNED_PLAYBOOK = {
    "company": "HN-One Freight Private Limited.",
    "ops_sender": "Jatin KoHLi (Ocean/Air OPS. & C.S)",
    "source_mailbox": "info@hnonefreight.com",
    "statutory_deadlines": {
        "damage_or_shortage_days": 14,
        "delay_days": 21,
        "non_delivery_days": 120,
        "invoice_discrepancy_days": 4,
        "rebook_or_cancel_notice_hours": 48,
    },
    "scenarios": [
        {"id": "TRACKING_UPDATE", "label": "Client Tracking Update / Quote Relay", "when": "Departed/Arrived/Notified/DLV update, client chasing, or *Quote*/*Unquote* relay."},
        {"id": "DELAY_ESCALATION", "label": "Flight Delay / Offload Escalation", "when": "Flight date changed, offloaded, or non-departure at origin/transit hub."},
        {"id": "WEIGHT_PC_DIFFERENCE", "label": "Weight / Pieces Difference & Post-TD Amendment", "when": "Portal locked after TD or carrier vs booked pieces/weight/dims mismatch."},
        {"id": "SPLIT_PARTIAL_UPLIFT", "label": "Split / Partial Upliftment & HLD", "when": "Part cargo arrived while balance lot is offloaded or on HLD at transit hub."},
        {"id": "HOLD_AND_PAYMENT_RELEASE", "label": "Hold Instruction / Payment Release", "when": "Payment held pending tracking date, dual-AWB hold, or GCR vs Express priority."},
        {"id": "CUSTOMS_DOCS_HOLD", "label": "Customs / EORI / FHL-FWB / RFS Hold", "when": "Missing HS Code, Europe EORI, FHL/FWB transmission, or RFS Commercial Invoice."},
        {"id": "BILLING_DISPUTE_CCA", "label": "Billing / EAW-EAP / Debit Note Query", "when": "EAP/EAW charge mismatch vs agreed rate, Debit Note, or 3-4 day invoice review."},
        {"id": "AIRLINE_CLAIM", "label": "Airline Preliminary & Liability Claim", "when": "Shortage, wet/physical damage, or severe delay requiring formal claim & settlement."},
        {"id": "AIRLINE_APPROVAL_REPLY", "label": "Airline Response & Approval Handler", "when": "Parse airline reply (CRM ref, Credit Note, rebooking, Express upgrade, GCR reject)."},
    ],
    "carrier_contacts": CARRIER_CONTACTS,
}


def _clean_awb(awb: str) -> str:
    return re.sub(r"[^0-9]", "", awb or "").strip()


def _format_awb_display(awb: str) -> str:
    clean = _clean_awb(awb)
    if len(clean) == 11:
        return f"{clean[:3]}-{clean[3:]}"
    return (awb or "").strip()


def _resolve_carrier_info(awb: str, carrier_name: Optional[str] = None) -> Dict[str, Any]:
    clean = _clean_awb(awb)
    prefix = clean[:3] if len(clean) >= 3 else ""
    info = dict(CARRIER_CONTACTS.get(prefix, {}))
    if not info:
        info = {
            "carrier": carrier_name or "Airline Cargo",
            "email": "",
            "claims_team": f"{carrier_name or 'Airline'} Cargo Customer Service",
            "portal": "",
            "verified": False,
        }
    elif carrier_name and not info.get("carrier"):
        info["carrier"] = carrier_name
    return info


def _build_signature(cfg: Dict[str, Any]) -> str:
    return (
        f"Thanks & Best Regards\n\n"
        f"{cfg.get('sender_name', 'Jatin KoHLi')}\n"
        f"{cfg.get('sender_title', 'Ocean/Air OPS. & C.S')}\n"
        f"{cfg.get('company_name', 'HN-One Freight Private Limited.')}\n"
        f"{cfg.get('company_tagline', '\"Delivering Excellence, Every Mile\"')}\n"
        f"Mobile : {cfg.get('company_phone', '+91 9711990524')}\n"
        f"Email  : {cfg.get('company_email', 'info@hnonefreight.com')}\n"
        f"Website : {cfg.get('company_website', 'www.hnonefreight.com')}"
    )


def _wrap_executive_html(subject: str, body_text: str, awb_display: str, badge_label: str, badge_color: str = "#0284c7") -> str:
    escaped_body = html_lib.escape(body_text).replace("\n", "<br>")
    escaped_subject = html_lib.escape(subject)
    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>{escaped_subject}</title></head>
<body style="margin:0; padding:16px 20px; background:#ffffff; font-family:Arial, Helvetica, sans-serif; font-size:14px; color:#222222; line-height:1.55;">
  <div style="max-width:640px;">
    {escaped_body}
  </div>
</body>
</html>"""


def classify_message_intent(text: str, awb_no: str = "") -> Dict[str, Any]:
    """
    Classifies any incoming client or airline email into the exact HN-One operational
    scenario, severity, and edge-case flags based on real mailbox patterns.
    """
    raw = (text or "").strip()
    lower = raw.lower()
    flags: List[str] = []

    if any(k in lower for k in ["payment on hold", "hold the below shipments", "hold until", "released the payment", "cheque"]):
        flags.append("PAYMENT_OR_SHIPMENT_HOLD")
    if any(k in lower for k in ["only one shipment", "split", "part shipment", "hld", "balance", "offload today"]):
        flags.append("SPLIT_OR_PARTIAL_UPLIFT")
    if any(k in lower for k in ["fhl", "fwb", "eori", "hs code", "hsn", "rfs", "pro-forma", "scomet", "t1", "tedi", "leo"]):
        flags.append("CUSTOMS_OR_EDI_HOLD")
    if any(k in lower for k in ["eap", "eaw", "debit note", "credit note", "tax invoice", "proforma invoice", "agreed rate", "bill"]):
        flags.append("BILLING_OR_INVOICE")
    if any(k in lower for k in ["amend the weight", "weight difference", "dimension", "vol wt", "after td", "shortage", "excess"]):
        flags.append("WEIGHT_OR_PIECES_DIFF")
    if any(k in lower for k in ["damage", "wet damage", "claim", "preliminary claim", "liability", "loss"]):
        flags.append("CLAIM_OR_DAMAGE")
    if any(k in lower for k in ["offload", "delay", "non-departure", "not departed", "rebook", "flight date", "capacity restriction"]):
        flags.append("DELAY_OR_OFFLOAD")
    if any(k in lower for k in ["express", "no claims for gcr", "gcr service", "inr 600", "priority"]):
        flags.append("GCR_VS_EXPRESS")

    # Priority decision tree
    if any(k in lower for k in ["credit note", "claim approved", "settled", "refund approved", "crm:", "no claims for gcr", "rebooked"]):
        rec = "AIRLINE_APPROVAL_REPLY"
        sev = "HIGH"
        reason = "Detected carrier decision / approval / rebooking / GCR policy response."
    elif "CLAIM_OR_DAMAGE" in flags and any(k in lower for k in ["damage", "wet", "shortage", "claim", "loss"]):
        rec = "AIRLINE_CLAIM"
        sev = "CRITICAL"
        reason = "Detected cargo damage, shortage, or formal claim keyword."
    elif "WEIGHT_OR_PIECES_DIFF" in flags:
        rec = "WEIGHT_PC_DIFFERENCE"
        sev = "HIGH"
        reason = "Detected post-TD weight/dimension amendment or pieces/weight mismatch."
    elif "SPLIT_OR_PARTIAL_UPLIFT" in flags:
        rec = "SPLIT_PARTIAL_UPLIFT"
        sev = "HIGH"
        reason = "Detected split cargo / partial arrival / HLD status on part lot."
    elif "CUSTOMS_OR_EDI_HOLD" in flags:
        rec = "CUSTOMS_DOCS_HOLD"
        sev = "HIGH"
        reason = "Detected FHL/FWB, EORI/HS Code, RFS, or customs document requirement."
    elif "BILLING_OR_INVOICE" in flags:
        rec = "BILLING_DISPUTE_CCA"
        sev = "MEDIUM"
        reason = "Detected EAW/EAP charge dispute, Debit Note, or invoice query."
    elif "PAYMENT_OR_SHIPMENT_HOLD" in flags:
        rec = "HOLD_AND_PAYMENT_RELEASE"
        sev = "HIGH"
        reason = "Detected client payment hold or shipment hold condition."
    elif "DELAY_OR_OFFLOAD" in flags:
        rec = "DELAY_ESCALATION"
        sev = "HIGH"
        reason = "Detected flight delay, offloading, or schedule change."
    else:
        rec = "TRACKING_UPDATE"
        sev = "LOW"
        reason = "Standard tracking status inquiry or milestone update."

    return {
        "awb_no": _format_awb_display(awb_no) if awb_no else "",
        "recommended_case_type": rec,
        "severity": sev,
        "detected_flags": flags,
        "reason": reason,
    }


def parse_airline_response(response_text: str, awb_no: str = "") -> Dict[str, Any]:
    """
    Analyzes an airline email response and extracts claim/rebooking outcome,
    CRM/Claim reference numbers, approved amounts, credit note numbers,
    and recommended next actions for both airline and client.
    """
    text = (response_text or "").strip()
    lower = text.lower()

    crm_match = re.search(r"(?:CRM[:\s#-]*|Claim\s*(?:Ref|No|Number|#)[:\s#-]*)([A-Z0-9-]{4,24})", text, re.IGNORECASE)
    claim_ref = crm_match.group(1).strip() if crm_match else ""

    cn_match = re.search(r"(?:Credit\s*Note|CN)[:\s#-]*([A-Z0-9-]{3,24})", text, re.IGNORECASE)
    credit_note_no = cn_match.group(1).strip() if cn_match else ""

    amt_match = re.search(r"(?:INR|Rs\.?|USD|\$|EUR|AED)\s*([0-9,]+(?:\.[0-9]{1,2})?)", text, re.IGNORECASE)
    extracted_amount = 0.0
    if amt_match:
        try:
            extracted_amount = float(amt_match.group(1).replace(",", ""))
        except ValueError:
            extracted_amount = 0.0

    if any(k in lower for k in ["credit note", "claim approved", "approved for settlement", "settled", "refund approved", "waiver approved", "agreed to compensate"]):
        outcome = "APPROVED"
        recommended_status = "APPROVED"
        summary = "Airline approved claim / credit note / waiver."
        next_action = "Record Credit Note / Approved Amount in Claims Ledger, notify Accounts, and send settlement confirmation to client."
    elif any(k in lower for k in ["partially approved", "partial settlement", "50%", "pro-rata"]):
        outcome = "PARTIALLY_APPROVED"
        recommended_status = "PARTIALLY_APPROVED"
        summary = "Airline offered partial claim approval."
        next_action = "Review approved vs claimed amount with client or escalate for full Montreal Convention liability."
    elif any(k in lower for k in ["rebooked", "recovered", "next available flight", "today's truck", "tomorrow departure", "subject to space"]):
        outcome = "REBOOKED_RECOVERY"
        recommended_status = "UNDER_AIRLINE_REVIEW"
        summary = "Airline acknowledged delay/offload and provided rebooking/recovery plan."
        next_action = "Relay airline recovery details to client using HN-One *Quote*/*Unquote* format and monitor upliftment."
    elif any(k in lower for k in ["express", "inr 600", "upgrade", "priority"]):
        outcome = "RATE_UPGRADE_OFFERED"
        recommended_status = "OPEN"
        summary = "Airline offered Express/Priority upliftment rate upgrade (GCR has no commitment)."
        next_action = "Seek client approval on Express rate upgrade vs waiting for next GCR space."
    elif any(k in lower for k in ["no claims for gcr", "cannot entertain", "claim rejected", "declined", "not liable", "non-transmitted of fhl"]):
        outcome = "REJECTED_GCR"
        recommended_status = "REJECTED"
        summary = "Airline rejected claim or cited GCR / FHL-FWB / force majeure terms."
        next_action = "Verify FHL/FWB & booking terms; if carrier fault persists, escalate to Regional Cargo Manager with supporting evidence."
    elif any(k in lower for k in ["kindly provide", "share documents", "submit", "invoice", "packing list", "survey report", "eori", "hs code", "send fhl"]):
        outcome = "INFO_REQUESTED"
        recommended_status = "UNDER_AIRLINE_REVIEW"
        summary = "Airline requested documents or EDI (FHL/FWB, EORI/HS, Commercial Invoice, Packing List, Survey)."
        next_action = "Transmit FHL/FWB or attach requested documents immediately to prevent further offload."
    else:
        outcome = "UNDER_REVIEW"
        recommended_status = "UNDER_AIRLINE_REVIEW"
        summary = "Airline acknowledged inquiry and is investigating with origin/transit station."
        next_action = "Follow up within 24 hours if no recovery flight or claim reference is issued."

    return {
        "awb_no": _format_awb_display(awb_no) if awb_no else "",
        "outcome": outcome,
        "recommended_status": recommended_status,
        "claim_ref": claim_ref,
        "credit_note_no": credit_note_no,
        "extracted_amount": extracted_amount,
        "summary": summary,
        "next_action": next_action,
    }


class EmailIntelligenceService:
    """Generates HN-One trained client & airline drafts and manages cargo claim cases."""

    def __init__(self, ledger_manager=None, email_svc=None):
        self.ledger = ledger_manager
        self.email_svc = email_svc

    def _get_cfg(self) -> Dict[str, Any]:
        if self.email_svc:
            return self.email_svc.get_config()
        return {
            "sender_name": "Jatin KoHLi",
            "sender_title": "Ocean/Air OPS. & C.S",
            "company_name": "HN-One Freight Private Limited.",
            "company_tagline": '"Delivering Excellence, Every Mile"',
            "company_phone": "+91 9711990524",
            "company_email": "info@hnonefreight.com",
            "company_website": "www.hnonefreight.com",
            "recipient_email": "kanha123raya@gmail.com",
        }

    def _lookup_shipment(self, awb: str) -> Dict[str, Any]:
        clean = _clean_awb(awb)
        if not self.ledger or not clean:
            return {}
        try:
            with self.ledger._get_connection() as conn:
                row = conn.execute(
                    """
                    SELECT awb_no, awb_clean, carrier_name,
                           source as origin, destination,
                           package_pieces as pieces, gross_weight as weight,
                           status, status_detail, latest_activity,
                           flight_code, raw_payload_json as raw_json
                    FROM master_awb_ledger
                    WHERE awb_clean = ? OR awb_no = ?
                    LIMIT 1
                    """,
                    (clean, awb),
                ).fetchone()
                return dict(row) if row else {}
        except Exception as e:
            logger.warning(f"Failed to lookup shipment {awb}: {e}")
            return {}

    def generate_draft_pack(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Generates both Client-facing and Airline-facing email drafts trained on
        HN-One's exact Sent/Inbox communication style. Never sends emails automatically.
        """
        cfg = self._get_cfg()
        sig = _build_signature(cfg)

        raw_awb = payload.get("awb_no") or payload.get("awb") or ""
        awb_clean = _clean_awb(raw_awb)
        awb_display = _format_awb_display(raw_awb) or "000-00000000"

        shipment = self._lookup_shipment(raw_awb)
        carrier = payload.get("carrier_name") or shipment.get("carrier_name") or ""
        carrier_info = _resolve_carrier_info(awb_display, carrier)
        carrier_name = carrier or carrier_info.get("carrier", "Airline Cargo")

        origin = (payload.get("origin") or shipment.get("origin") or "DEL").upper()
        dest = (payload.get("destination") or shipment.get("destination") or "DEST").upper()
        status = payload.get("status") or shipment.get("status") or "IN_TRANSIT"
        latest_act = payload.get("latest_activity") or shipment.get("latest_activity") or shipment.get("status_detail") or "---"
        flight_details = payload.get("flight_details") or shipment.get("flight_code") or "---"

        booked_pcs = payload.get("booked_pieces") if payload.get("booked_pieces") is not None else shipment.get("pieces")
        booked_wt = payload.get("booked_weight") or shipment.get("weight") or "---"
        actual_pcs = payload.get("actual_pieces")
        actual_wt = payload.get("actual_weight") or ""

        discrepancy_summary = (payload.get("discrepancy_summary") or "").strip()
        airline_msg = (payload.get("airline_response_text") or "").strip()
        client_msg = (payload.get("client_message") or "").strip()
        claim_amount = float(payload.get("claim_amount") or 0.0)
        currency = payload.get("currency") or "INR"
        client_name = payload.get("client_name") or "Sir/Ma’am"

        combined_context = "\n".join(x for x in [discrepancy_summary, airline_msg, client_msg] if x)
        intent_info = classify_message_intent(combined_context, awb_display) if combined_context else None
        case_type = (payload.get("case_type") or "TRACKING_UPDATE").upper()
        if case_type == "AUTO":
            if intent_info:
                case_type = intent_info["recommended_case_type"]
            elif actual_pcs is not None or actual_wt:
                case_type = "WEIGHT_PC_DIFFERENCE"
            elif claim_amount > 0:
                case_type = "AIRLINE_CLAIM"
            else:
                case_type = "TRACKING_UPDATE"
            if not intent_info:
                intent_info = {
                    "awb_no": awb_display,
                    "recommended_case_type": case_type,
                    "severity": "MEDIUM" if case_type != "TRACKING_UPDATE" else "LOW",
                    "detected_flags": [],
                    "reason": "Auto-selected from AWB / numeric fields.",
                }

        VALID_CASE_TYPES = {
            "TRACKING_UPDATE", "DELAY_ESCALATION", "WEIGHT_PC_DIFFERENCE",
            "SPLIT_PARTIAL_UPLIFT", "HOLD_AND_PAYMENT_RELEASE", "CUSTOMS_DOCS_HOLD",
            "BILLING_DISPUTE_CCA", "AIRLINE_CLAIM", "AIRLINE_APPROVAL_REPLY",
        }
        if case_type not in VALID_CASE_TYPES:
            case_type = "TRACKING_UPDATE"

        parsed_airline = parse_airline_response(airline_msg, awb_display) if airline_msg else None

        client_subject = f"[HN-One Update] AWB {awb_display} ({origin} - {dest})"
        airline_subject = f"AWB {awb_display} | {origin} - {dest} - Operational Inquiry"
        client_body = ""
        airline_body = ""

        if case_type == "TRACKING_UPDATE":
            if airline_msg:
                client_subject = f"Re: AWB {awb_display} | {origin} - {dest} - Shipment Update"
                client_body = (
                    f"Dear {client_name},\n\n"
                    f"Greetings From HN-One,\n\n"
                    f"Kindly note the airline message below for your reference.\n\n"
                    f"*Quote*\n{airline_msg}\n*Unquote*\n\n"
                    f"AWB Number : {awb_display}\n"
                    f"Carrier    : {carrier_name}\n"
                    f"Routing    : {origin} -> {dest}\n"
                    f"Current St.: {status}\n\n"
                    f"We are closely monitoring the movement and will keep you updated.\n\n"
                    f"{sig}"
                )
            else:
                st_up = status.upper()
                if st_up == "DELIVERED":
                    lead = f"Kindly note that the shipment was delivered (DLV) at the {dest} destination."
                elif "ARRIV" in st_up:
                    lead = f"Kindly note that the shipment has arrived at the {dest} destination."
                elif "DEPART" in st_up or "TRANSIT" in st_up:
                    lead = f"Kindly note the shipment has departed from {origin}."
                else:
                    lead = "Please find the latest shipment status update below for your reference:"

                client_subject = f"[HN-One Update] AWB {awb_display} - {status} ({origin} -> {dest})"
                client_body = (
                    f"Dear {client_name},\n\n"
                    f"Greetings From HN-One,\n\n"
                    f"{lead}\n\n"
                    f"AWB Number : {awb_display}\n"
                    f"Carrier    : {carrier_name}\n"
                    f"Routing    : {origin} -> {dest}\n"
                    f"Pieces / Wt: {booked_pcs if booked_pcs is not None else '---'} pcs / {booked_wt}\n"
                    f"Current St.: {status}\n"
                    f"Flight(s)  : {flight_details}\n"
                    f"Latest Act.: {latest_act}\n\n"
                    f"{sig}"
                )

            airline_subject = f"Status Confirmation Required – AWB {awb_display} | {origin} - {dest}"
            airline_body = (
                f"Dear {carrier_info.get('claims_team', carrier_name + ' Team')},\n\n"
                f"Greetings from HN-One.\n\n"
                f"Kindly confirm the current upliftment and movement status of the below shipment, "
                f"as our customer is urgently following up with us:\n\n"
                f"AWB No.      : {awb_display}\n"
                f"Routing      : {origin} -> {dest}\n"
                f"Pieces / Wt  : {booked_pcs if booked_pcs is not None else '---'} pcs / {booked_wt}\n"
                f"Flight Plan  : {flight_details}\n\n"
                f"We appreciate your prompt update.\n\n"
                f"{sig}"
            )

        elif case_type == "DELAY_ESCALATION":
            reason_note = discrepancy_summary or "Flight date changed / shipment offloaded without prior upliftment confirmation."
            airline_subject = f"Shipment Delay & Reason for Non-Departure – AWB {awb_display} | Destination {dest}"
            airline_body = (
                f"Dear {carrier_info.get('claims_team', carrier_name + ' Team')},\n\n"
                f"We would like to seek your urgent clarification regarding the below shipment:\n\n"
                f"AWB No.        : {awb_display}\n"
                f"Carrier        : {carrier_name}\n"
                f"Routing        : {origin} -> {dest}\n"
                f"Pieces / Wt    : {booked_pcs if booked_pcs is not None else '---'} pcs / {booked_wt}\n"
                f"Flight Details : {flight_details}\n"
                f"Issue Observed : {reason_note}\n\n"
                f"As per tracking, the shipment has faced a departure delay/offloading. "
                f"Our customer is urgently following up and any further delay impacts our payment and delivery commitments.\n\n"
                f"Kindly confirm on priority:\n"
                f"1. The valid reason for this flight change / offloading.\n"
                f"2. Confirmed recovery flight details and guaranteed upliftment date.\n\n"
                f"{sig}"
            )
            client_subject = f"Re: [HN-One Advisory] Flight Schedule / Delay Update – AWB {awb_display}"
            client_body = (
                f"Dear {client_name},\n\n"
                f"Greetings From HN-One,\n\n"
                f"Please note that we are actively following up with {carrier_name} regarding the movement of AWB {awb_display} ({origin} -> {dest}).\n\n"
                f"Current Update: {reason_note}\n"
                f"Latest Flight / Status: {flight_details} | {status}\n\n"
                f"We have escalated this with the airline operations team for priority upliftment on the next available flight "
                f"and will share their confirmed recovery plan as soon as received.\n\n"
                f"{sig}"
            )

        elif case_type == "WEIGHT_PC_DIFFERENCE":
            diff_text = discrepancy_summary or (
                f"Booked: {booked_pcs or '---'} pcs / {booked_wt} vs "
                f"Actual/Reported: {actual_pcs if actual_pcs is not None else '---'} pcs / {actual_wt or '---'}"
            )
            airline_subject = f"Request for Weight / Pieces Amendment & Verification – AWB NO. {awb_display}"
            airline_body = (
                f"Dear {carrier_info.get('claims_team', carrier_name + ' Team')},\n\n"
                f"Greetings of the day!\n\n"
                f"With reference to the shipment under AWB No. {awb_display} ({origin} -> {dest}), "
                f"our operations team has observed a weight / package discrepancy after Terminal Delivery (TD):\n\n"
                f"AWB No.              : {awb_display}\n"
                f"Booked Pieces / Wt   : {booked_pcs if booked_pcs is not None else '---'} pcs / {booked_wt}\n"
                f"Actual / Reported    : {actual_pcs if actual_pcs is not None else '---'} pcs / {actual_wt or '---'}\n"
                f"Discrepancy Details  : {diff_text}\n"
                f"Target Flight        : {flight_details}\n\n"
                f"Since the portal does not permit weight/pieces amendment after TD, we kindly request you to verify "
                f"the physical acceptance record and amend the MAWB / issue CCA as per the final AWB.\n\n"
                f"Your prompt assistance in this matter would be highly appreciated.\n\n"
                f"{sig}"
            )
            client_subject = f"Important: Cargo Weight / Pieces Discrepancy Notice – AWB {awb_display}"
            client_body = (
                f"Dear {client_name},\n\n"
                f"Greetings From HN-One,\n\n"
                f"Kindly note a cargo weight/pieces difference reported during carrier acceptance/tracking for AWB {awb_display} ({origin} -> {dest}):\n\n"
                f"Booked / Manifested : {booked_pcs if booked_pcs is not None else '---'} pcs / {booked_wt}\n"
                f"Carrier Reported    : {actual_pcs if actual_pcs is not None else '---'} pcs / {actual_wt or '---'}\n"
                f"Summary             : {diff_text}\n\n"
                f"We have already requested {carrier_name} for physical re-verification and AWB/CCA amendment. "
                f"Kindly confirm if any revised CI/Packing List is required from your end.\n\n"
                f"{sig}"
            )

        elif case_type == "SPLIT_PARTIAL_UPLIFT":
            split_note = discrepancy_summary or "Part shipment arrived/uplifted while remaining pieces/tonnage are offloaded or on HLD."
            airline_subject = f"URGENT: Split Shipment / Part Cargo Offload & HLD Clarification – AWB {awb_display}"
            airline_body = (
                f"Dear {carrier_info.get('claims_team', carrier_name + ' Team')},\n\n"
                f"We are escalating a critical split-shipment issue on AWB {awb_display} ({origin} -> {dest}):\n\n"
                f"Booked Total     : {booked_pcs if booked_pcs is not None else '---'} pcs / {booked_wt}\n"
                f"Uplifted / Actual: {actual_pcs if actual_pcs is not None else '---'} pcs / {actual_wt or '---'}\n"
                f"Split / HLD Note : {split_note}\n"
                f"Flight Plan      : {flight_details}\n\n"
                f"Part of the cargo has moved/arrived while the remaining lot is showing offloaded / HLD. "
                f"Our customer has raised a strong escalation as both lots are required together at destination.\n\n"
                f"Kindly confirm on immediate priority:\n"
                f"1. Exact reason for HLD / partial offload of the balance cargo.\n"
                f"2. Confirmed flight schedule for the remaining pieces/weight.\n\n"
                f"{sig}"
            )
            client_subject = f"Re: Split Upliftment & Balance Cargo Update – AWB {awb_display}"
            client_body = (
                f"Dear {client_name},\n\n"
                f"Greetings From HN-One,\n\n"
                f"We sincerely regret the inconvenience caused by the partial upliftment on AWB {awb_display} ({origin} -> {dest}).\n\n"
                f"Booked Total     : {booked_pcs if booked_pcs is not None else '---'} pcs / {booked_wt}\n"
                f"Status Summary   : {split_note}\n\n"
                f"We have escalated the balance lot with {carrier_name} on top priority to ensure immediate connection on the next available flight. "
                f"We will share the confirmed recovery flight details shortly.\n\n"
                f"{sig}"
            )

        elif case_type == "HOLD_AND_PAYMENT_RELEASE":
            hold_note = discrepancy_summary or "Shipment / payment hold pending tracking reflection or Express vs GCR confirmation."
            airline_subject = f"Hold / Priority Upliftment Confirmation – AWB {awb_display} | {origin} - {dest}"
            airline_body = (
                f"Dear {carrier_info.get('claims_team', carrier_name + ' Team')},\n\n"
                f"With reference to AWB {awb_display} ({origin} -> {dest}), please note the current operational requirement:\n"
                f"{hold_note}\n\n"
                f"Kindly confirm:\n"
                f"1. Whether the shipment can be uplifted on today's/confirmed schedule under current booking.\n"
                f"2. If GCR space is restricted, please share Express upgrade option / rate differential.\n\n"
                f"Note: Please await our written confirmation before any rebooking/cancellation.\n\n"
                f"{sig}"
            )
            client_subject = f"Re: Shipment Upliftment & Service Confirmation – AWB {awb_display}"
            client_body = (
                f"Dear {client_name},\n\n"
                f"Greetings From HN-One,\n\n"
                f"Thank you for your update regarding AWB {awb_display} ({origin} -> {dest}).\n\n"
                f"Note on Service & Upliftment: {hold_note}\n"
                f"Please note that under General Cargo (GCR) service, airlines do not provide guaranteed upliftment commitments "
                f"and flight schedules remain subject to space. If the shipment is time-sensitive, we recommend Express Service "
                f"for priority upliftment (or we can hold/rebook per airline 48-hour notice policy).\n\n"
                f"Kindly confirm how you would like us to proceed.\n\n"
                f"{sig}"
            )

        elif case_type == "CUSTOMS_DOCS_HOLD":
            doc_note = discrepancy_summary or "Carrier/Customs requested FHL/FWB transmission, EORI/HS Code, or Commercial Invoice/Packing List."
            airline_subject = f"Customs / EDI Documents & FHL-FWB Submission – AWB {awb_display}"
            airline_body = (
                f"Dear {carrier_info.get('claims_team', carrier_name + ' Team')},\n\n"
                f"With reference to AWB {awb_display} ({origin} -> {dest}), please note:\n"
                f"{doc_note}\n\n"
                f"We are transmitting the updated FHL/FWB and attaching the required Commercial Invoice (non-proforma), "
                f"Packing List, and HS Code / EORI details for customs/RFS clearance.\n\n"
                f"Kindly confirm receipt and release the shipment for onward upliftment.\n\n"
                f"{sig}"
            )
            client_subject = f"Urgent Docs Required (HS Code / EORI / Invoice) – AWB {awb_display}"
            client_body = (
                f"Dear {client_name},\n\n"
                f"Greetings From HN-One,\n\n"
                f"Kindly note that {carrier_name} / Customs requires the following details on priority to clear and uplift AWB {awb_display} ({origin} -> {dest}):\n\n"
                f"Requirement: {doc_note}\n"
                f"Important : HS Code is mandatory on MAWB, and EORI number is mandatory on MAWB/HAWB for Europe transit/destination. "
                f"Pro-forma invoices are not accepted by customs.\n\n"
                f"Kindly share the revised Commercial Invoice & Packing List at the earliest so there is no flight miss.\n\n"
                f"{sig}"
            )

        elif case_type == "BILLING_DISPUTE_CCA":
            bill_note = discrepancy_summary or "Discrepancy between agreed booking rate / EAW-EAP charges and billed invoice."
            airline_subject = f"Invoice / CCA Charge Review Request – AWB {awb_display}"
            airline_body = (
                f"Dear {carrier_info.get('claims_team', carrier_name + ' Team')},\n\n"
                f"With reference to AWB {awb_display} ({origin} -> {dest}), we request a review of the billed charges:\n"
                f"Discrepancy: {bill_note}\n\n"
                f"Kindly verify against the agreed booking rate / EAW submission and issue a revised Debit/Credit Note or CCA.\n\n"
                f"{sig}"
            )
            client_subject = f"Re: Invoice / Charge Clarification – AWB {awb_display}"
            client_body = (
                f"Dear {client_name},\n\n"
                f"Greetings From HN-One,\n\n"
                f"Thank you for highlighting the billing query on AWB {awb_display} ({origin} -> {dest}):\n"
                f"Query: {bill_note}\n\n"
                f"We have escalated this with our Accounts & Carrier Billing team to verify against the agreed rate and EAW/weight receipt. "
                f"As per our 3–4 day invoice review window, we will share the revised Debit/Tax Invoice or Credit Note shortly.\n\n"
                f"{sig}"
            )

        elif case_type == "AIRLINE_CLAIM":
            diff_text = discrepancy_summary or "Cargo shortage / damage / inordinate delay observed upon delivery."
            amt_str = f"{currency} {claim_amount:,.2f}" if claim_amount > 0 else "To be quantified as per Commercial Invoice"
            airline_subject = f"PRELIMINARY NOTICE & LIABILITY CLAIM – AWB {awb_display} | {origin} - {dest}"
            airline_body = (
                f"Dear {carrier_info.get('claims_team', carrier_name + ' Claims Team')},\n\n"
                f"WITHOUT PREJUDICE\n\n"
                f"Please treat this communication as our formal Preliminary Notice of Claim under the Montreal Convention / "
                f"IATA Conditions of Carriage for the below shipment:\n\n"
                f"AWB No.              : {awb_display}\n"
                f"Carrier              : {carrier_name}\n"
                f"Routing              : {origin} -> {dest}\n"
                f"Flight Details       : {flight_details}\n"
                f"Booked Pieces / Wt   : {booked_pcs if booked_pcs is not None else '---'} pcs / {booked_wt}\n"
                f"Delivered / Actual   : {actual_pcs if actual_pcs is not None else '---'} pcs / {actual_wt or '---'}\n"
                f"Incident / Claim Type: {diff_text}\n"
                f"Estimated Claim Value: {amt_str}\n\n"
                f"Supporting Documents (available / attached upon claim registration):\n"
                f"  - Copy of MAWB & HAWB\n"
                f"  - Commercial Invoice & Packing List\n"
                f"  - Delivery Receipt / Cargo Irregularity Report (CIR) / Survey Photographs\n\n"
                f"Kindly register this claim on priority, share the Claim Reference Number, and advise on approval / Credit Note settlement.\n\n"
                f"{sig}"
            )
            client_subject = f"Re: Claim Initiation & Carrier Escalation – AWB {awb_display}"
            client_body = (
                f"Dear {client_name},\n\n"
                f"Greetings From HN-One,\n\n"
                f"With reference to the irregularity reported on AWB {awb_display} ({origin} -> {dest}), "
                f"please note that we have formally lodged a Preliminary Claim with {carrier_name} to protect your claim rights within statutory timelines.\n\n"
                f"Discrepancy : {diff_text}\n"
                f"Claim Value : {amt_str}\n\n"
                f"To process the formal liability settlement with the airline, kindly share (if not already provided):\n"
                f"  1. Signed Commercial Invoice & Packing List\n"
                f"  2. Consignee Delivery Receipt with damage/shortage remarks\n"
                f"  3. Photographs / Joint Survey Report\n\n"
                f"We will keep you updated as soon as the airline issues a Claim Reference and approval.\n\n"
                f"{sig}"
            )

        elif case_type == "AIRLINE_APPROVAL_REPLY":
            outcome = parsed_airline["outcome"] if parsed_airline else "UNDER_REVIEW"
            ref = (parsed_airline or {}).get("claim_ref") or "Pending"
            cn = (parsed_airline or {}).get("credit_note_no") or ""
            amt = (parsed_airline or {}).get("extracted_amount") or claim_amount

            if outcome in ("APPROVED", "PARTIALLY_APPROVED"):
                client_subject = f"Claim Approved Update – AWB {awb_display} (Ref: {ref})"
                client_body = (
                    f"Dear {client_name},\n\n"
                    f"Greetings From HN-One,\n\n"
                    f"We are pleased to inform you that {carrier_name} has approved the claim/adjustment for AWB {awb_display}.\n\n"
                    f"Airline Reference : {ref}\n"
                    f"Credit Note No.   : {cn or 'Being issued'}\n"
                    f"Approved Amount   : {currency} {amt:,.2f}\n\n"
                    f"Our Accounts team is coordinating the Credit Note / settlement adjustment and will share the final statement shortly.\n\n"
                    f"{sig}"
                )
                airline_subject = f"Re: Claim Approval & Credit Note Confirmation – AWB {awb_display} (Ref: {ref})"
                airline_body = (
                    f"Dear {carrier_info.get('claims_team', carrier_name + ' Team')},\n\n"
                    f"Thank you for your confirmation and approval regarding AWB {awb_display} (Ref: {ref}).\n\n"
                    f"Kindly share the official Credit Note copy ({cn or 'as approved'}) at your earliest convenience so our Accounts team can close the settlement.\n\n"
                    f"{sig}"
                )
            else:
                client_subject = f"Re: Carrier Update – AWB {awb_display} ({origin} -> {dest})"
                client_body = (
                    f"Dear {client_name},\n\n"
                    f"Greetings From HN-One,\n\n"
                    f"Kindly note the airline message below for your reference.\n\n"
                    f"*Quote*\n{airline_msg or 'Carrier is reviewing the shipment.'}\n*Unquote*\n\n"
                    f"Next Step: {(parsed_airline or {}).get('next_action', 'Monitoring with carrier.')}\n\n"
                    f"{sig}"
                )
                airline_subject = f"Re: Follow-up on AWB {awb_display} ({origin} -> {dest})"
                airline_body = (
                    f"Dear {carrier_info.get('claims_team', carrier_name + ' Team')},\n\n"
                    f"Thank you for your update on AWB {awb_display}. "
                    f"Kindly treat this shipment on priority and confirm the final resolution / upliftment details.\n\n"
                    f"{sig}"
                )

        if client_msg and case_type == "TRACKING_UPDATE" and not airline_msg:
            client_body = client_body.replace(
                "Please find the latest shipment status update below for your reference:",
                "Thank you for your email. Please find the latest shipment status update below for your reference:"
            )

        return {
            "awb_no": awb_display,
            "awb_clean": awb_clean,
            "carrier_name": carrier_name,
            "carrier_email": carrier_info.get("email", ""),
            "carrier_email_verified": bool(carrier_info.get("verified", False)),
            "client_email": payload.get("client_email") or cfg.get("recipient_email", "kanha123raya@gmail.com"),
            "origin": origin,
            "destination": dest,
            "case_type": case_type,
            "detected_intent": intent_info,
            "parsed_airline": parsed_airline,
            "client_draft": {
                "subject": client_subject,
                "body_text": client_body,
                "body_html": _wrap_executive_html(client_subject, client_body, awb_display, "CLIENT DRAFT", "#0284c7"),
            },
            "airline_draft": {
                "subject": airline_subject,
                "body_text": airline_body,
                "body_html": _wrap_executive_html(airline_subject, airline_body, awb_display, "AIRLINE DRAFT", "#d97706"),
            },
        }

    def create_claim_case(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self.ledger:
            raise RuntimeError("Ledger not initialized")
        drafts = self.generate_draft_pack(payload)
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        parsed = drafts.get("parsed_airline") or {}
        intent = drafts.get("detected_intent") or {}
        status = payload.get("status") or parsed.get("recommended_status") or "OPEN"
        severity = payload.get("severity") or intent.get("severity") or "MEDIUM"

        with self.ledger._get_connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO cargo_claims_cases (
                    awb_clean, awb_no, carrier_name, origin, destination,
                    case_type, severity, status,
                    booked_pieces, booked_weight, actual_pieces, actual_weight,
                    discrepancy_summary, claim_amount, approved_amount, currency,
                    airline_claim_ref, credit_note_no, airline_email, client_email,
                    airline_response_text, airline_outcome,
                    client_draft_subject, client_draft_body,
                    airline_draft_subject, airline_draft_body,
                    notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    drafts["awb_clean"],
                    drafts["awb_no"],
                    drafts["carrier_name"],
                    drafts["origin"],
                    drafts["destination"],
                    drafts["case_type"],
                    severity.upper(),
                    status.upper(),
                    payload.get("booked_pieces"),
                    payload.get("booked_weight") or "",
                    payload.get("actual_pieces"),
                    payload.get("actual_weight") or "",
                    payload.get("discrepancy_summary") or "",
                    float(payload.get("claim_amount") or 0.0),
                    float(payload.get("approved_amount") or parsed.get("extracted_amount") or 0.0),
                    payload.get("currency") or "INR",
                    payload.get("airline_claim_ref") or parsed.get("claim_ref") or "",
                    payload.get("credit_note_no") or parsed.get("credit_note_no") or "",
                    drafts["carrier_email"],
                    drafts["client_email"],
                    payload.get("airline_response_text") or "",
                    parsed.get("outcome") or "",
                    drafts["client_draft"]["subject"],
                    drafts["client_draft"]["body_text"],
                    drafts["airline_draft"]["subject"],
                    drafts["airline_draft"]["body_text"],
                    payload.get("notes") or "",
                    now_iso,
                    now_iso,
                ),
            )
            conn.commit()
            case_id = cur.lastrowid
        return self.get_claim_case(case_id) or {}

    def list_claim_cases(
        self,
        status: Optional[str] = None,
        case_type: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        if not self.ledger:
            return {"cases": [], "stats": {}}

        clauses: List[str] = []
        params: List[Any] = []
        if status and status.upper() != "ALL":
            clauses.append("status = ?")
            params.append(status.upper())
        if case_type and case_type.upper() != "ALL":
            clauses.append("case_type = ?")
            params.append(case_type.upper())
        if search and search.strip():
            q = f"%{search.strip()}%"
            clauses.append("(awb_no LIKE ? OR carrier_name LIKE ? OR discrepancy_summary LIKE ? OR airline_claim_ref LIKE ?)")
            params.extend([q, q, q, q])

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.ledger._get_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM cargo_claims_cases {where_sql} ORDER BY id DESC LIMIT ?",
                params + [limit],
            ).fetchall()
            cases = [dict(r) for r in rows]

            stats_row = conn.execute(
                """
                SELECT
                    COUNT(*) as total,
                    SUM(CASE WHEN status IN ('OPEN', 'PRELIMINARY_SENT', 'FORMAL_CLAIM_FILED', 'UNDER_AIRLINE_REVIEW') THEN 1 ELSE 0 END) as active_count,
                    SUM(CASE WHEN status IN ('APPROVED', 'PARTIALLY_APPROVED') THEN 1 ELSE 0 END) as approved_count,
                    COALESCE(SUM(claim_amount), 0) as total_claimed,
                    COALESCE(SUM(approved_amount), 0) as total_approved
                FROM cargo_claims_cases
                """
            ).fetchone()
            stats = dict(stats_row) if stats_row else {}

        return {"cases": cases, "stats": stats}

    def get_claim_case(self, case_id: int) -> Optional[Dict[str, Any]]:
        if not self.ledger:
            return None
        with self.ledger._get_connection() as conn:
            row = conn.execute("SELECT * FROM cargo_claims_cases WHERE id = ?", (case_id,)).fetchone()
            return dict(row) if row else None

    def update_claim_case(self, case_id: int, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        existing = self.get_claim_case(case_id)
        if not existing or not self.ledger:
            return None

        allowed = {
            "status", "severity", "booked_pieces", "booked_weight", "actual_pieces", "actual_weight",
            "discrepancy_summary", "claim_amount", "approved_amount", "currency",
            "airline_claim_ref", "credit_note_no", "airline_email", "client_email",
            "airline_response_text", "airline_outcome",
            "client_draft_subject", "client_draft_body",
            "airline_draft_subject", "airline_draft_body", "notes",
        }
        updates = {k: v for k, v in patch.items() if k in allowed and v is not None}

        if "airline_response_text" in updates and updates["airline_response_text"]:
            parsed = parse_airline_response(updates["airline_response_text"], existing["awb_no"])
            updates.setdefault("airline_outcome", parsed["outcome"])
            if not patch.get("status"):
                updates["status"] = parsed["recommended_status"]
            if parsed["claim_ref"] and not updates.get("airline_claim_ref"):
                updates["airline_claim_ref"] = parsed["claim_ref"]
            if parsed["credit_note_no"] and not updates.get("credit_note_no"):
                updates["credit_note_no"] = parsed["credit_note_no"]
            if parsed["extracted_amount"] > 0 and not updates.get("approved_amount"):
                updates["approved_amount"] = parsed["extracted_amount"]

        if not updates:
            return existing

        updates["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        set_sql = ", ".join([f"{k} = ?" for k in updates.keys()])
        vals = list(updates.values()) + [case_id]

        with self.ledger._get_connection() as conn:
            conn.execute(f"UPDATE cargo_claims_cases SET {set_sql} WHERE id = ?", vals)
            conn.commit()
        return self.get_claim_case(case_id)

    def dispatch_case_email(self, case_id: int, target: str, override_recipient: Optional[str] = None) -> Dict[str, Any]:
        """Explicitly dispatches either the 'client' or 'airline' draft via email_service."""
        case = self.get_claim_case(case_id)
        if not case:
            return {"status": "error", "message": f"Claim case #{case_id} not found"}
        if not self.email_svc:
            return {"status": "error", "message": "Email service unavailable"}

        target_norm = (target or "client").lower()
        if target_norm == "airline":
            recipient = override_recipient or case.get("airline_email") or self._get_cfg().get("recipient_email")
            subject = case.get("airline_draft_subject") or f"AWB {case['awb_no']} Inquiry"
            body_text = case.get("airline_draft_body") or ""
            badge = "AIRLINE CLAIM / ESCALATION"
            color = "#d97706"
        else:
            recipient = override_recipient or case.get("client_email") or self._get_cfg().get("recipient_email")
            subject = case.get("client_draft_subject") or f"[HN-One Update] AWB {case['awb_no']}"
            body_text = case.get("client_draft_body") or ""
            badge = "CLIENT UPDATE"
            color = "#0284c7"

        body_html = _wrap_executive_html(subject, body_text, case["awb_no"], badge, color)
        res = self.email_svc.dispatch_email(
            awb_clean=case["awb_clean"],
            awb_no=case["awb_no"],
            carrier_name=case.get("carrier_name") or "",
            subject=subject,
            update_type=f"{case['case_type']}_{target_norm.upper()}",
            change_summary=f"Case #{case_id} ({target_norm}) - {case['case_type']}",
            body_text=body_text,
            body_html=body_html,
            recipient=recipient,
        )

        if target_norm == "airline" and case["status"] == "OPEN" and case["case_type"] == "AIRLINE_CLAIM":
            self.update_claim_case(case_id, {"status": "PRELIMINARY_SENT"})

        return res

    def sync_cases_from_active_alerts(self, limit: int = 50) -> Dict[str, Any]:
        """
        Automatically converts active (non-dismissed) shipment_alerts from the tracking
        engine into pre-drafted HN-One cases in cargo_claims_cases (idempotent, zero duplicates).
        Never dispatches emails automatically — drafts are staged for human review.
        """
        if not self.ledger:
            return {"created_count": 0, "skipped_existing": 0, "created_ids": []}

        created_ids: List[int] = []
        skipped_existing = 0

        with self.ledger._get_connection() as conn:
            alerts = conn.execute(
                """
                SELECT a.id, a.awb_clean, a.awb_no, a.carrier_name, a.alert_type,
                       a.severity, a.title, a.details_json,
                       l.source as origin, l.destination,
                       l.package_pieces as pieces, l.gross_weight as weight,
                       l.status as ledger_status
                FROM shipment_alerts a
                LEFT JOIN master_awb_ledger l ON l.awb_clean = a.awb_clean
                WHERE a.is_dismissed = 0
                ORDER BY a.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        for row in alerts:
            a = dict(row)
            awb_clean = a.get("awb_clean") or _clean_awb(a.get("awb_no") or "")
            if not awb_clean:
                continue

            alert_type = (a.get("alert_type") or "").upper()
            ledger_status = (a.get("ledger_status") or "").upper()
            if any(k in alert_type for k in ("DISCREPANCY", "WEIGHT", "PIECES")):
                case_type = "AIRLINE_CLAIM" if ledger_status in ("DELIVERED", "ARRIVED") else "WEIGHT_PC_DIFFERENCE"
            elif any(k in alert_type for k in ("SPLIT", "PARTIAL")):
                case_type = "SPLIT_PARTIAL_UPLIFT"
            elif any(k in alert_type for k in ("STUCK", "DELAY", "24H")):
                case_type = "DELAY_ESCALATION"
            else:
                case_type = "TRACKING_UPDATE"

            with self.ledger._get_connection() as conn:
                existing = conn.execute(
                    """
                    SELECT id FROM cargo_claims_cases
                    WHERE awb_clean = ? AND case_type = ? AND status NOT IN ('CLOSED', 'RESOLVED')
                    LIMIT 1
                    """,
                    (awb_clean, case_type),
                ).fetchone()
            if existing:
                skipped_existing += 1
                continue

            sev = (a.get("severity") or "HIGH").upper()
            if sev == "WARNING":
                sev = "HIGH"

            created = self.create_claim_case({
                "awb_no": a.get("awb_no") or awb_clean,
                "carrier_name": a.get("carrier_name") or "",
                "origin": a.get("origin") or "",
                "destination": a.get("destination") or "",
                "booked_pieces": a.get("pieces"),
                "booked_weight": a.get("weight") or "",
                "case_type": case_type,
                "severity": sev,
                "discrepancy_summary": a.get("title") or f"Auto-detected alert: {alert_type}",
                "notes": f"Auto-generated from shipment_alert #{a['id']} ({alert_type})",
            })
            if created and created.get("id"):
                created_ids.append(created["id"])

        return {
            "created_count": len(created_ids),
            "skipped_existing": skipped_existing,
            "created_ids": created_ids,
        }


email_intelligence = EmailIntelligenceService()
