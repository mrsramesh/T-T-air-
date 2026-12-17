"""
HN-One Automated Email Notification & Dispatch Engine.
Sends real-time branded cargo status, milestone, and flight schedule notifications
to designated recipients (default: kanha123raya@gmail.com) whenever an AWB updates.
"""

import base64
import hashlib
import json
import logging
import os
import re
import smtplib
import threading
import time
from datetime import datetime
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Optional

from bulk_tracker.models import UnifiedTrackingRecord

logger = logging.getLogger("bulk_tracker.email_service")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BANNER_IMAGE_PATH = PROJECT_ROOT / "static" / "images" / "hnone_banner.jpg"

DEFAULT_TEMPLATES = {
    "greeting": "Dear Sir/Ma’am,\n\nGreetings From HN-One,",
    "departed": "Kindly note that shipment {flight_prefix}has departed from {event_location}{date_inline}.",
    "arrived": "Please note that shipment {flight_prefix}arrived at the {event_location} destination{date_inline}.",
    "notified": "Kindly note that the shipment has notified at the {event_location} destination{date_inline}.",
    "delivered": "Kindly note that the shipment was delivered (DLV) at the {event_location} destination{date_inline}.",
    "flight_schedule": "Please find the tentative flight schedule below for your reference:",
    "discrepancy": "Important Notice: A cargo quantity/weight discrepancy was reported by {carrier} for AWB {awb}: {discrepancy}.",
    "status_update": "Kindly note the latest update for AWB {awb} ({origin} -> {destination}): {clean_activity}{date_inline}.",
    "closing": "Thanks & Best Regards",
}

DEFAULT_CONFIG = {
    "enabled": True,
    "recipient_email": "kanha123raya@gmail.com",
    "sender_name": "Jatin KoHLi",
    "sender_title": "Ocean/Air OPS. & C.S",
    "company_name": "HN-One Freight Private Limited.",
    "company_tagline": '"Delivering Excellence, Every Mile"',
    "company_phone": "+91 9711990524",
    "company_email": "info@hnonefreight.com",
    "company_website": "www.hnonefreight.com",
    "smtp_host": os.environ.get("SMTP_HOST", ""),
    "smtp_port": int(os.environ.get("SMTP_PORT", 587)),
    "smtp_user": os.environ.get("SMTP_USER", ""),
    "smtp_password": os.environ.get("SMTP_PASSWORD", ""),
    "smtp_from": os.environ.get("SMTP_FROM", "info@hnonefreight.com"),
    "smtp_use_tls": True,
    "notify_on_status_change": True,
    "notify_on_flight_schedule": True,
    "notify_on_delivery": True,
    "notify_on_discrepancy": True,
    "template_style": "human_clean",
    "templates": dict(DEFAULT_TEMPLATES),
}


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def render_email_template(template_str: str, context: Dict[str, Any]) -> str:
    """Safely renders a user-editable email template with fallback for unknown placeholders."""
    try:
        return (template_str or "").format_map(_SafeDict(context))
    except Exception:
        return template_str or ""


class EmailNotificationService:
    """Manages automated HN-One branded email updates for cargo shipments."""

    def __init__(self, ledger_manager=None):
        self.ledger = ledger_manager
        self._lock = threading.Lock()
        self._smtp_send_lock = threading.Lock()
        self._last_smtp_sent_ts: float = 0.0
        self._min_smtp_interval_sec: float = 1.5
        self._banner_base64: Optional[str] = None
        self._load_banner_base64()

    def _load_banner_base64(self):
        try:
            if BANNER_IMAGE_PATH.exists():
                with open(BANNER_IMAGE_PATH, "rb") as f:
                    self._banner_base64 = base64.b64encode(f.read()).decode("utf-8")
        except Exception as e:
            logger.warning(f"Could not load banner image: {e}")

    def get_config(self) -> Dict[str, Any]:
        """Loads email configuration from database kv store or fallback defaults."""
        cfg = dict(DEFAULT_CONFIG)
        cfg["templates"] = dict(DEFAULT_TEMPLATES)
        if self.ledger:
            try:
                val = self.ledger.get_setting("email_notification_config", None)
                if val:
                    loaded = json.loads(val) if isinstance(val, str) else (val if isinstance(val, dict) else {})
                    loaded_tpls = loaded.pop("templates", None)
                    cfg.update(loaded)
                    if isinstance(loaded_tpls, dict):
                        merged_tpls = dict(DEFAULT_TEMPLATES)
                        merged_tpls.update({k: v for k, v in loaded_tpls.items() if v is not None})
                        cfg["templates"] = merged_tpls
            except Exception as e:
                logger.warning(f"Failed to load email config from DB: {e}")
        return cfg

    def save_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """Saves updated email configuration into DB kv store."""
        cur = self.get_config()
        patch_copy = dict(patch)
        if isinstance(patch_copy.get("templates"), dict):
            merged = dict(cur.get("templates") or DEFAULT_TEMPLATES)
            merged.update(patch_copy.pop("templates"))
            cur["templates"] = merged
        cur.update(patch_copy)
        if self.ledger:
            try:
                self.ledger.save_setting("email_notification_config", json.dumps(cur))
            except Exception as e:
                logger.error(f"Failed to save email config to DB: {e}")
        return cur

    @staticmethod
    def _extract_airport_code(val: Any) -> str:
        """Normalizes airport field whether it is a string ('DEL') or dict ({'code': 'DEL', 'name': 'Delhi'})."""
        if isinstance(val, dict):
            code = (val.get("code") or val.get("iata") or "").strip()
            name = (val.get("name") or "").strip()
            return code or name
        return str(val or "").strip()

    @staticmethod
    def _parse_dt_any(val: Any) -> Optional[datetime]:
        s = str(val or "").strip()
        if not s:
            return None
        # Strip timezone suffix like +05:30 or -04:00 or Z for local wall-clock formatting
        s_clean = re.sub(r"([+-]\d{2}:\d{2}|Z)$", "", s).strip()
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%b-%Y %H:%M", "%d-%b-%Y", "%d %b %Y"):
            try:
                return datetime.strptime(s_clean[:19], fmt)
            except Exception:
                continue
        return None

    @classmethod
    def _format_human_date(cls, dt: Optional[datetime], upper_month: bool = False) -> str:
        if not dt:
            return ""
        mon = dt.strftime("%b").upper() if upper_month else dt.strftime("%b")
        return f"{dt.day} {mon} {dt.year}"

    def _extract_structured_flights(self, record: UnifiedTrackingRecord) -> List[Dict[str, Any]]:
        """Extracts, normalizes, and chronologically sorts flight legs with dates & HH:MM times."""
        raw_flights = (record.raw_data or {}).get("flights") if getattr(record, "raw_data", None) else None
        record_flights = getattr(record, "flights", None) or raw_flights or []
        structured: List[Dict[str, Any]] = []

        if record_flights and isinstance(record_flights, list):
            for idx, fl in enumerate(record_flights):
                if isinstance(fl, dict):
                    f_no = str(fl.get("flight_number") or fl.get("flight_no") or "").strip()
                    f_date_raw = fl.get("flight_date") or fl.get("departure_date") or fl.get("date") or ""
                    sched_dep = fl.get("scheduled_departure") or ""
                    act_dep = fl.get("actual_departure") or ""
                    sched_arr = fl.get("scheduled_arrival") or ""
                    act_arr = fl.get("actual_arrival") or ""
                    f_dept = self._extract_airport_code(fl.get("departure_airport") or fl.get("origin") or "")
                    f_arr = self._extract_airport_code(fl.get("arrival_airport") or fl.get("destination") or "")
                else:
                    f_no = str(getattr(fl, "flight_number", None) or getattr(fl, "flight_no", "") or "").strip()
                    f_date_raw = getattr(fl, "flight_date", "") or getattr(fl, "departure_date", "") or getattr(fl, "date", "") or ""
                    sched_dep = getattr(fl, "scheduled_departure", "") or ""
                    act_dep = getattr(fl, "actual_departure", "") or ""
                    sched_arr = getattr(fl, "scheduled_arrival", "") or ""
                    act_arr = getattr(fl, "actual_arrival", "") or ""
                    f_dept = self._extract_airport_code(getattr(fl, "departure_airport", "") or getattr(fl, "origin", ""))
                    f_arr = self._extract_airport_code(getattr(fl, "arrival_airport", "") or getattr(fl, "destination", ""))

                if not f_no:
                    continue

                dep_dt = self._parse_dt_any(act_dep) or self._parse_dt_any(sched_dep) or self._parse_dt_any(f_date_raw)
                arr_dt = self._parse_dt_any(act_arr) or self._parse_dt_any(sched_arr)
                dep_time = dep_dt.strftime("%H:%M") if (act_dep or sched_dep) and dep_dt else ""
                arr_time = arr_dt.strftime("%H:%M") if (act_arr or sched_arr) and arr_dt else ""
                date_str = self._format_human_date(dep_dt, upper_month=True) or str(f_date_raw or "").strip()

                route = f"{f_dept} - {f_arr}".strip(" -")
                # Format: LH6981S 7 DEC 2026 10:00 PUJ - SDQ 12:00
                line_parts = [f_no]
                if date_str:
                    line_parts.append(date_str)
                if dep_time:
                    line_parts.append(dep_time)
                if route:
                    line_parts.append(route)
                if arr_time:
                    line_parts.append(arr_time)

                structured.append({
                    "flight_no": f_no,
                    "origin": f_dept,
                    "destination": f_arr,
                    "dep_dt": dep_dt,
                    "arr_dt": arr_dt,
                    "is_completed": bool(act_arr or act_dep),
                    "is_arrived": bool(act_arr),
                    "sort_key": (dep_dt.isoformat() if dep_dt else "9999-99-99", idx),
                    "line": " ".join(line_parts),
                })

        structured.sort(key=lambda x: x["sort_key"])
        return structured

    def _format_flight_schedule_text(self, record: UnifiedTrackingRecord) -> str:
        """
        Formats ALL chronological flight schedule lines with their Date & Departure/Arrival times.
        """
        structured = self._extract_structured_flights(record)
        flights: List[str] = [f["line"] for f in structured] if structured else []

        if not flights and record.flight_details and record.flight_details != "---":
            raw_fls = [x.strip() for x in record.flight_details.split(",") if x.strip()]
            flights.extend(raw_fls)

        if flights:
            lines = ["Tentative flight schedule:"]
            lines.extend(flights)
            return "\n".join(lines)
        return ""

    def _format_flight_schedule_html(self, record: UnifiedTrackingRecord) -> str:
        """Formats an HTML flight schedule table."""
        flights = []
        raw_flights = (record.raw_data or {}).get("flights") if getattr(record, "raw_data", None) else None
        record_flights = getattr(record, "flights", None) or raw_flights or []

        if record_flights and isinstance(record_flights, list):
            for fl in record_flights:
                if isinstance(fl, dict):
                    f_no = str(fl.get("flight_number") or fl.get("flight_no") or "").strip()
                    f_date = str(fl.get("departure_date") or fl.get("date") or "---").strip()
                    f_dept = self._extract_airport_code(fl.get("departure_airport") or fl.get("origin") or "")
                    f_arr = self._extract_airport_code(fl.get("arrival_airport") or fl.get("destination") or "")
                    f_st = fl.get("status") or "SCHEDULED"
                else:
                    f_no = str(getattr(fl, "flight_number", None) or getattr(fl, "flight_no", "") or "").strip()
                    f_date = str(getattr(fl, "departure_date", "") or getattr(fl, "date", "") or "").strip()
                    f_dept = self._extract_airport_code(getattr(fl, "departure_airport", "") or getattr(fl, "origin", ""))
                    f_arr = self._extract_airport_code(getattr(fl, "arrival_airport", "") or getattr(fl, "destination", ""))
                    f_st = getattr(fl, "status", "") or "SCHEDULED"
                if f_no:
                    flights.append({
                        "flight_no": f_no,
                        "date": f_date or "---",
                        "route": f"{f_dept} - {f_arr}".strip(" -"),
                        "status": f_st,
                    })

        if not flights and record.flight_details and record.flight_details != "---":
            raw_fls = [x.strip() for x in record.flight_details.split(",") if x.strip()]
            for rf in raw_fls:
                flights.append({
                    "flight_no": rf,
                    "date": "Scheduled",
                    "route": f"{record.origin or '---'} - {record.destination or '---'}",
                    "status": record.status,
                })

        if not flights:
            return ""

        rows_html = "".join([
            f"""<tr style="border-bottom:1px solid #e5e7eb;">
                <td style="padding:8px 12px; font-weight:700; color:#1e3a8a; font-family:monospace;">{fl['flight_no']}</td>
                <td style="padding:8px 12px; color:#4b5563;">{fl['date']}</td>
                <td style="padding:8px 12px; font-weight:600; color:#111827;">{fl['route']}</td>
                <td style="padding:8px 12px;"><span style="background:#ecfdf5; color:#065f46; font-size:11px; font-weight:700; padding:2px 8px; border-radius:4px;">{fl['status'] or 'SCHEDULED'}</span></td>
            </tr>"""
            for fl in flights
        ])

        return f"""
        <div style="margin:16px 0; border:1px solid #e5e7eb; border-radius:8px; overflow:hidden;">
            <div style="background:#f8fafc; padding:10px 14px; font-weight:700; font-size:13px; color:#1e293b; border-bottom:1px solid #e5e7eb;">
                ✈️ Tentative Flight Schedule
            </div>
            <table style="width:100%; border-collapse:collapse; font-size:13px; text-align:left;">
                <thead>
                    <tr style="background:#f1f5f9; color:#64748b; font-size:11px; text-transform:uppercase;">
                        <th style="padding:8px 12px;">Flight</th>
                        <th style="padding:8px 12px;">Date</th>
                        <th style="padding:8px 12px;">Segment</th>
                        <th style="padding:8px 12px;">Status</th>
                    </tr>
                </thead>
                <tbody>
                    {rows_html}
                </tbody>
            </table>
        </div>
        """

    def generate_email_content(
        self,
        record: UnifiedTrackingRecord,
        update_type: str,
        change_summary: str,
        prev_data: Optional[Dict[str, Any]] = None,
        thread_history: Optional[List[Dict[str, Any]]] = None,
        thread_seq: int = 1,
    ) -> Dict[str, str]:
        """
        Builds the exact email subject, body text, and body HTML
        matching the user's template:
        Dear Sir/Ma’am,
        Greetings From HN-One,
        .....update .......
        Thanks & Best Regards
        kanhiya lal
        Ocean/Air OPS. & C.S
        HN-One Freight Private Limited.
        ...
        """
        cfg = self.get_config()
        tpls = cfg.get("templates") or DEFAULT_TEMPLATES
        template_style = (cfg.get("template_style") or "human_clean").strip().lower()

        awb = record.awb or record.raw_input
        carrier = record.carrier_name or "Airline Carrier"
        origin = record.origin or "---"
        dest = record.destination or "---"
        status = record.status or "IN_TRANSIT"
        pieces = record.pieces if record.pieces is not None else "---"
        weight = record.weight or "---"
        latest_act = record.latest_activity or record.status_detail or "---"
        flight_text = self._format_flight_schedule_text(record)
        flight_inline = f" ({record.flight_details})" if getattr(record, "flight_details", None) and record.flight_details != "---" else ""

        # Extract human-friendly event flight, airport location, and event date
        structured_flights = self._extract_structured_flights(record)
        event_flight_no = ""
        event_location = dest if "ARRIV" in status.upper() or "DELIV" in status.upper() or "NOTIF" in status.upper() else origin
        event_date_str = ""

        # Check activity string e.g. "RCF - Shipment processed on flight 4Y004 (MUC - PUJ)"
        m_act = re.search(r"flight\s+([A-Z0-9]{2,8})\s*\(\s*([A-Z]{3})\s*-\s*([A-Z]{3})\s*\)", latest_act, re.I)
        if m_act:
            event_flight_no = m_act.group(1).upper()
            if "DEPART" in status.upper():
                event_location = m_act.group(2).upper()
            else:
                event_location = m_act.group(3).upper()

        if not event_flight_no and structured_flights:
            completed = [f for f in structured_flights if f["is_completed"]]
            ref_fl = completed[-1] if completed else structured_flights[0]
            event_flight_no = ref_fl["flight_no"]
            if not m_act:
                if "DEPART" in status.upper() and ref_fl["origin"]:
                    event_location = ref_fl["origin"]
                elif ref_fl["destination"] and ("ARRIV" in status.upper() or "TRANSIT" in status.upper()):
                    event_location = ref_fl["destination"]

        if event_flight_no and structured_flights:
            match_fl = next((f for f in structured_flights if f["flight_no"].upper() == event_flight_no.upper()), None)
            if match_fl:
                ref_dt = match_fl["arr_dt"] if ("ARRIV" in status.upper() and match_fl["arr_dt"]) else match_fl["dep_dt"]
                event_date_str = self._format_human_date(ref_dt, upper_month=False)

        if not event_date_str:
            m_dt = re.search(r"(\d{1,2}[-\s][A-Za-z]{3}[-\s]\d{4})", f"{latest_act} {record.status_detail or ''}")
            if m_dt:
                parsed_m = self._parse_dt_any(m_dt.group(1))
                event_date_str = self._format_human_date(parsed_m, upper_month=False) or m_dt.group(1)

        if (not event_location or event_location == "---") and getattr(record, "latest_location", None):
            event_location = record.latest_location

        flight_prefix = f"{event_flight_no} " if event_flight_no else ""
        date_inline = f" on {event_date_str}" if event_date_str else ""
        clean_activity = re.sub(r"\s*\(Status:[^)]+\)", "", latest_act).strip()

        tpl_ctx = {
            "awb": awb,
            "carrier": carrier,
            "origin": origin,
            "destination": dest,
            "status": status,
            "pieces": pieces,
            "weight": weight,
            "latest_activity": latest_act,
            "clean_activity": clean_activity,
            "flight_summary": record.flight_details or "---",
            "flight_inline": flight_inline,
            "flight_prefix": flight_prefix,
            "event_location": event_location or dest or origin,
            "date_inline": date_inline,
            "discrepancy": change_summary,
        }

        # Build Dynamic Subject: Single-thread conversation in Gmail / Outlook
        if thread_seq > 1:
            subject = f"Re: [HN-One Update] AWB {awb} - {change_summary}"
        else:
            subject = f"[HN-One Update] AWB {awb} - {change_summary}"

        # Build natural human-like main message using dynamic editable templates
        st_upper = status.upper()
        if update_type == "CARGO_DISCREPANCY":
            main_msg = render_email_template(tpls.get("discrepancy", DEFAULT_TEMPLATES["discrepancy"]), tpl_ctx)
        elif update_type == "DELIVERED" or st_upper == "DELIVERED":
            main_msg = render_email_template(tpls.get("delivered", DEFAULT_TEMPLATES["delivered"]), tpl_ctx)
        elif "NOTIF" in st_upper or "NOTIFIED" in latest_act.upper():
            main_msg = render_email_template(tpls.get("notified", DEFAULT_TEMPLATES["notified"]), tpl_ctx)
        elif "ARRIV" in st_upper:
            main_msg = render_email_template(tpls.get("arrived", DEFAULT_TEMPLATES["arrived"]), tpl_ctx)
        elif "DEPART" in st_upper or "TRANSIT" in st_upper:
            main_msg = render_email_template(tpls.get("departed", DEFAULT_TEMPLATES["departed"]), tpl_ctx)
        elif update_type == "FLIGHT_SCHEDULE":
            main_msg = render_email_template(tpls.get("flight_schedule", DEFAULT_TEMPLATES["flight_schedule"]), tpl_ctx)
        else:
            main_msg = render_email_template(tpls.get("status_update", DEFAULT_TEMPLATES["status_update"]), tpl_ctx)

        greeting_text = render_email_template(tpls.get("greeting", DEFAULT_TEMPLATES["greeting"]), tpl_ctx)
        closing_text = render_email_template(tpls.get("closing", DEFAULT_TEMPLATES["closing"]), tpl_ctx)

        update_text_lines = [main_msg]
        if flight_text:
            update_text_lines.append(flight_text)
        elif latest_act and latest_act != "---" and latest_act not in main_msg:
            update_text_lines.append(f"Latest Update: {latest_act}")

        # Thread Journey History (only included in executive_card mode; kept clean in human_clean mode)
        thread_text_block = ""
        if template_style == "executive_card" and thread_history and len(thread_history) > 0:
            hist_lines = [
                "\n════════════════════════════════════════════════════════════",
                f"📜 SHIPMENT THREAD JOURNEY HISTORY (AWB {awb}) — Total Updates: {thread_seq}",
                "════════════════════════════════════════════════════════════"
            ]
            for h in thread_history:
                s_num = h.get("thread_seq") or "?"
                t_str = h.get("sent_at", "")
                summ = h.get("change_summary") or h.get("update_type", "Update")
                hist_lines.append(f"  • Update #{s_num} [{t_str}]: {summ}")
            hist_lines.append(f"  • Update #{thread_seq} [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]: {change_summary} (Status: {status}) [CURRENT]")
            hist_lines.append("════════════════════════════════════════════════════════════\n")
            thread_text_block = "\n".join(hist_lines)

        update_content_text = "\n".join(update_text_lines)

        # Plain Text Body
        body_text = f"""{greeting_text}

{update_content_text}
{thread_text_block}
{closing_text}
{cfg.get('sender_name', 'Jatin KoHLi')}
{cfg.get('sender_title', 'Ocean/Air OPS. & C.S')}
{cfg.get('company_name', 'HN-One Freight Private Limited.')}
{cfg.get('company_tagline', '"Delivering Excellence, Every Mile"')}
Mobile : {cfg.get('company_phone', '+91 9711990524')}
Email : {cfg.get('company_email', 'info@hnonefreight.com')}
Website : {cfg.get('company_website', 'www.hnonefreight.com')}
"""

        # HTML Body
        flight_html = self._format_flight_schedule_html(record)
        banner_img_tag = ""
        if self._banner_base64:
            banner_img_tag = f"""<div style="margin-top:20px; border-top:1px solid #e5e7eb; padding-top:16px;">
                <img src="cid:hnone_banner" alt="HN-One Cargo Show 2026" style="max-width:100%; width:540px; height:auto; display:block; border-radius:6px; border:1px solid #e2e8f0;" />
            </div>"""

        status_col = "#059669" if status.upper() == "DELIVERED" else ("#0284c7" if "TRANSIT" in status.upper() or "ARRIVED" in status.upper() else "#d97706")

        # HTML Thread History Box
        thread_html_box = ""
        if thread_history and len(thread_history) > 0:
            hist_items = []
            for h in thread_history:
                s_num = h.get("thread_seq") or "?"
                t_str = h.get("sent_at", "")
                summ = h.get("change_summary") or h.get("update_type", "Update")
                hist_items.append(f"""
                <div style="display:flex; align-items:flex-start; margin-bottom:7px; font-size:12.5px;">
                    <span style="background:#e2e8f0; color:#475569; font-weight:700; font-size:11px; padding:1px 6px; border-radius:4px; margin-right:8px; font-family:monospace;">#{s_num}</span>
                    <div style="flex:1;">
                        <span style="color:#64748b; font-size:11px; margin-right:6px; font-family:monospace;">[{t_str}]</span>
                        <span style="color:#334155; font-weight:500;">{summ}</span>
                    </div>
                </div>
                """)
            hist_items.append(f"""
            <div style="display:flex; align-items:flex-start; margin-bottom:4px; font-size:12.5px; background:#e0f2fe; padding:6px 8px; border-radius:6px;">
                <span style="background:#0284c7; color:#ffffff; font-weight:700; font-size:11px; padding:1px 6px; border-radius:4px; margin-right:8px; font-family:monospace;">#{thread_seq}</span>
                <div style="flex:1;">
                    <span style="color:#0369a1; font-size:11px; margin-right:6px; font-family:monospace;">[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]</span>
                    <strong style="color:#0c4a6e;">{change_summary} (Status: {status})</strong>
                    <span style="font-size:10px; background:#0284c7; color:#fff; padding:1px 5px; border-radius:8px; margin-left:6px; font-weight:700;">LATEST</span>
                </div>
            </div>
            """)
            thread_html_box = f"""
            <div style="margin-top:20px; background:#f8fafc; border:1px solid #cbd5e1; border-radius:8px; padding:14px;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; border-bottom:1px solid #e2e8f0; padding-bottom:6px;">
                    <strong style="font-size:13px; color:#0f172a;">📜 Single-Thread Journey Timeline (AWB {awb})</strong>
                    <span style="font-size:11px; background:#e0f2fe; color:#0369a1; padding:2px 8px; border-radius:10px; font-weight:700;">Threaded #{thread_seq}</span>
                </div>
                {''.join(hist_items)}
            </div>
            """

        if template_style != "executive_card":
            # Human-Like HN-One Clean Email (matches real info@hnonefreight.com Sent emails)
            import html as _html
            greeting_html = "<br>".join(_html.escape(greeting_text).splitlines())
            main_msg_html = _html.escape(main_msg).replace("\n", "<br>")
            flight_lines_html = ""
            if flight_text:
                flight_lines_html = (
                    '<div style="margin-top:8px;">'
                    + "<br>".join(_html.escape(flight_text).splitlines())
                    + "</div>"
                )
            elif latest_act and latest_act != "---" and latest_act not in main_msg:
                flight_lines_html = f'<div style="margin-top:8px; color:#334155;">{_html.escape(latest_act)}</div>'

            banner_clean = ""
            if self._banner_base64:
                banner_clean = '<div style="margin-top:14px;"><img src="cid:hnone_banner" alt="HN-One Freight" style="max-width:100%; width:460px; height:auto; display:block;" /></div>'

            body_html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="margin:0; padding:16px 20px; background:#ffffff; font-family:Arial, Helvetica, sans-serif; font-size:14px; color:#222222; line-height:1.55;">
  <div style="max-width:640px; color:#222222; background:#ffffff;">
    <div style="margin-bottom:14px;">{greeting_html}</div>
    <div style="margin-bottom:18px;">
      {main_msg_html}
      {flight_lines_html}
    </div>
    <div style="margin-top:18px; font-size:13px; line-height:1.45; color:#222222;">
      <div style="font-size:12px; color:#444444;">{_html.escape(closing_text)}</div>
      <div style="font-weight:700; margin-top:2px;">{_html.escape(cfg.get('sender_name', 'Jatin KoHLi'))}</div>
      <div style="font-weight:700;">{_html.escape(cfg.get('sender_title', 'Ocean/Air OPS. & C.S'))}</div>
      <div style="font-weight:700; color:#1e4b8f; font-size:14px; margin-top:2px;">{_html.escape(cfg.get('company_name', 'HN-One Freight Private Limited.'))}</div>
      <div style="font-style:italic; color:#6b7280; font-size:12.5px;">{_html.escape(cfg.get('company_tagline', '"Delivering Excellence, Every Mile"'))}</div>
      <div style="margin-top:6px; font-size:12.5px;">
        Mobile : <a href="tel:{_html.escape(cfg.get('company_phone', '+91 9711990524'))}" style="color:#1155cc; text-decoration:underline;">{_html.escape(cfg.get('company_phone', '+91 9711990524'))}</a><br>
        Email : <a href="mailto:{_html.escape(cfg.get('company_email', 'info@hnonefreight.com'))}" style="color:#1155cc; text-decoration:underline;">{_html.escape(cfg.get('company_email', 'info@hnonefreight.com'))}</a><br>
        Website : <a href="http://{_html.escape(cfg.get('company_website', 'www.hnonefreight.com'))}" style="color:#1155cc; text-decoration:underline;">{_html.escape(cfg.get('company_website', 'www.hnonefreight.com'))}</a>
      </div>
      {banner_clean}
    </div>
  </div>
</body>
</html>"""
            return {
                "subject": subject,
                "body_text": body_text,
                "body_html": body_html,
            }

        body_html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="margin:0; padding:20px; background-color:#f1f5f9; font-family:'Segoe UI', Arial, sans-serif; color:#1e293b; line-height:1.6;">
    <div style="max-width:600px; margin:0 auto; background:#ffffff; border-radius:10px; overflow:hidden; border:1px solid #e2e8f0; box-shadow:0 4px 6px -1px rgba(0,0,0,0.05);">
        
        <!-- Brand Header Bar -->
        <div style="background:#0a2540; padding:16px 24px; display:flex; justify-content:space-between; align-items:center;">
            <div style="color:#ffffff; font-size:18px; font-weight:800; letter-spacing:0.5px;">
                HN-One <span style="font-weight:400; font-size:13px; color:#93c5fd;">Freight Air Ops</span>
            </div>
            <div style="background:#1e3a8a; color:#e0f2fe; font-size:11px; font-weight:700; padding:3px 10px; border-radius:12px; font-family:monospace;">
                AWB {awb}
            </div>
        </div>

        <div style="padding:28px 24px;">
            <p style="margin:0 0 8px 0; font-size:15px; font-weight:600; color:#0f172a;">Dear Sir/Ma’am,</p>
            <p style="margin:0 0 18px 0; font-size:15px; color:#334155;">Greetings From <strong>HN-One</strong>,</p>

            <!-- Main Update Box -->
            <div style="background:#f8fafc; border-left:4px solid {status_col}; border-radius:0 8px 8px 0; padding:16px; margin-bottom:20px;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
                    <span style="font-size:12px; font-weight:700; text-transform:uppercase; color:#64748b; letter-spacing:0.5px;">Shipment Update</span>
                    <span style="background:{status_col}; color:#ffffff; font-size:12px; font-weight:700; padding:3px 10px; border-radius:12px;">{status}</span>
                </div>
                
                <table style="width:100%; font-size:13.5px; border-collapse:collapse;">
                    <tr>
                        <td style="padding:4px 0; color:#64748b; width:35%;">Air Waybill (AWB):</td>
                        <td style="padding:4px 0; font-weight:700; font-family:monospace; color:#0f172a;">{awb}</td>
                    </tr>
                    <tr>
                        <td style="padding:4px 0; color:#64748b;">Carrier Airline:</td>
                        <td style="padding:4px 0; font-weight:600; color:#0f172a;">{carrier}</td>
                    </tr>
                    <tr>
                        <td style="padding:4px 0; color:#64748b;">Routing Segment:</td>
                        <td style="padding:4px 0; font-weight:700; color:#1e40af;">{origin} &rarr; {dest}</td>
                    </tr>
                    <tr>
                        <td style="padding:4px 0; color:#64748b;">Pieces & Weight:</td>
                        <td style="padding:4px 0; color:#0f172a;">{pieces} pcs / {weight}</td>
                    </tr>
                    <tr>
                        <td style="padding:4px 0; color:#64748b;">Latest Activity:</td>
                        <td style="padding:4px 0; color:#0f172a; font-weight:600;">{latest_act}</td>
                    </tr>
                </table>
            </div>

            <!-- Optional Flight Schedule Box -->
            {flight_html}

            <!-- Single-Thread Journey Timeline Box -->
            {thread_html_box}

            <!-- Sign-Off Block -->
            <div style="margin-top:24px; padding-top:16px; border-top:1px solid #e5e7eb; font-size:13.5px; color:#334155; line-height:1.5;">
                <p style="margin:0 0 6px 0; font-weight:600;">Thanks & Best Regards,</p>
                <p style="margin:0; font-size:15px; font-weight:700; color:#0a2540;">{cfg.get('sender_name', 'kanhiya lal')}</p>
                <p style="margin:0; color:#64748b; font-weight:500;">{cfg.get('sender_title', 'Ocean/Air OPS. & C.S')}</p>
                <p style="margin:2px 0 0 0; font-weight:700; color:#0f172a;">{cfg.get('company_name', 'HN-One Freight Private Limited.')}</p>
                <p style="margin:0; font-style:italic; color:#059669; font-size:12px;">{cfg.get('company_tagline', '"Delivering Excellence, Every Mile"')}</p>
                
                <table style="margin-top:10px; font-size:12.5px; color:#475569;">
                    <tr>
                        <td style="padding:2px 0; font-weight:600;">Mobile</td>
                        <td style="padding:2px 8px;">:</td>
                        <td><a href="tel:{cfg.get('company_phone', '+919711990524')}" style="color:#0284c7; text-decoration:none; font-weight:600;">{cfg.get('company_phone', '+91 9711990524')}</a></td>
                    </tr>
                    <tr>
                        <td style="padding:2px 0; font-weight:600;">Email</td>
                        <td style="padding:2px 8px;">:</td>
                        <td><a href="mailto:info@hnonefreight.com" style="color:#0284c7; text-decoration:none;">info@hnonefreight.com</a></td>
                    </tr>
                    <tr>
                        <td style="padding:2px 0; font-weight:600;">Website</td>
                        <td style="padding:2px 8px;">:</td>
                        <td><a href="http://www.hnonefreight.com" target="_blank" style="color:#0284c7; text-decoration:none;">www.hnonefreight.com</a></td>
                    </tr>
                </table>
            </div>

            <!-- Banner Graphic -->
            {banner_img_tag}
        </div>

        <div style="background:#f8fafc; padding:12px 24px; text-align:center; font-size:11px; color:#94a3b8; border-top:1px solid #f1f5f9;">
            Automated tracking notification dispatched by AeroTrack Pro &copy; {datetime.now().year} HN-One Freight.
        </div>
    </div>
</body>
</html>"""

        return {
            "subject": subject,
            "body_text": body_text,
            "body_html": body_html,
        }

    def dispatch_email(
        self,
        awb_clean: str,
        awb_no: str,
        carrier_name: str,
        subject: str,
        update_type: str,
        change_summary: str,
        body_text: str,
        body_html: str,
        recipient: Optional[str] = None,
        update_hash: Optional[str] = None,
        thread_id: Optional[str] = None,
        thread_seq: Optional[int] = None,
        message_id: Optional[str] = None,
        in_reply_to: Optional[str] = None,
        references_header: Optional[str] = None,
        skip_smtp: bool = False,
    ) -> Dict[str, Any]:
        """
        Dispatches email to recipient (live SMTP if configured, else logged/simulated)
        and persists record in `email_notifications` table.
        Ensures RFC 5322 single-thread conversation grouping in Gmail & Outlook.
        """
        cfg = self.get_config()
        target_email = (recipient or cfg.get("recipient_email") or "kanha123raya@gmail.com").strip()
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        clean = (awb_clean or re.sub(r"[^0-9]", "", awb_no or "")).strip()
        t_id = thread_id or f"th_{clean}"

        # Resolve thread history for In-Reply-To and References headers
        prev_records = []
        if self.ledger:
            try:
                with self.ledger._get_connection() as conn:
                    rows = conn.execute(
                        """
                        SELECT id, thread_id, thread_seq, message_id, sent_at
                        FROM email_notifications
                        WHERE thread_id = ? OR awb_clean = ?
                        ORDER BY id ASC
                        """,
                        (t_id, clean),
                    ).fetchall()
                    prev_records = [dict(r) for r in rows]
            except Exception as e:
                logger.warning(f"Error querying existing thread history: {e}")

        if thread_seq is None:
            thread_seq = len(prev_records) + 1

        if not message_id:
            message_id = f"<hnone-{clean}-seq{thread_seq}-{int(time.time())}@hnonefreight.com>"

        if prev_records and not in_reply_to:
            prev_msg = prev_records[-1].get("message_id")
            root_msg = prev_records[0].get("message_id") or prev_msg
            in_reply_to = prev_msg
            if not references_header:
                references_header = f"{root_msg} {prev_msg}".strip() if root_msg != prev_msg else root_msg

        status = "SIMULATED"
        error_msg = None

        smtp_host = (cfg.get("smtp_host") or "").strip()
        smtp_user = (cfg.get("smtp_user") or "").strip()
        smtp_pass = (cfg.get("smtp_password") or "").strip()
        smtp_port = int(cfg.get("smtp_port") or 587)
        smtp_from = (cfg.get("smtp_from") or "").strip()
        if not smtp_from or (smtp_from == "info@hnonefreight.com" and smtp_user and smtp_user != "info@hnonefreight.com"):
            smtp_from = smtp_user or "info@hnonefreight.com"

        # Check if live SMTP is configured and auto-send is not disabled
        if skip_smtp:
            status = "SIMULATED"
            error_msg = "Logged to Emails thread only (Gmail auto-send is OFF)."
            logger.info(f"Email thread logged locally (SMTP auto-send OFF) for AWB {awb_no} (Thread #{thread_seq})")
        elif smtp_host and smtp_user:
            try:
                msg = MIMEMultipart("related")
                msg["Subject"] = subject
                msg["From"] = f"HN-One Freight <{smtp_from}>"
                msg["To"] = target_email
                msg["Date"] = datetime.now().strftime("%a, %d %b %Y %H:%M:%S +0530")

                # Single-thread RFC 5322 conversation headers (Gmail / Outlook thread nesting)
                msg["Message-ID"] = message_id
                if in_reply_to:
                    msg["In-Reply-To"] = in_reply_to
                if references_header:
                    msg["References"] = references_header
                msg["Thread-Topic"] = f"AWB {awb_no} - {carrier_name}"

                msg_alternative = MIMEMultipart("alternative")
                msg.attach(msg_alternative)

                part_text = MIMEText(body_text, "plain", "utf-8")
                part_html = MIMEText(body_html, "html", "utf-8")
                msg_alternative.attach(part_text)
                msg_alternative.attach(part_html)

                # Attach banner image as inline CID
                if BANNER_IMAGE_PATH.exists():
                    try:
                        with open(BANNER_IMAGE_PATH, "rb") as img_f:
                            img_data = img_f.read()
                            img_part = MIMEImage(img_data)
                            img_part.add_header("Content-ID", "<hnone_banner>")
                            img_part.add_header("Content-Disposition", "inline", filename="hnone_banner.jpg")
                            msg.attach(img_part)
                    except Exception as img_err:
                        logger.warning(f"Failed to attach CID banner image: {img_err}")

                # Rate-limited sequential SMTP send to prevent Gmail 421/rate-limit bans during bulk Safe Chunked runs
                last_err = None
                for attempt in range(3):
                    try:
                        with self._smtp_send_lock:
                            elapsed = time.time() - self._last_smtp_sent_ts
                            if elapsed < self._min_smtp_interval_sec:
                                time.sleep(self._min_smtp_interval_sec - elapsed)
                            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                                if cfg.get("smtp_use_tls", True):
                                    server.starttls()
                                server.login(smtp_user, smtp_pass)
                                server.sendmail(smtp_from, [target_email], msg.as_string())
                            self._last_smtp_sent_ts = time.time()
                        last_err = None
                        break
                    except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, smtplib.SMTPResponseException) as smtp_err:
                        last_err = smtp_err
                        code = getattr(smtp_err, "smtp_code", 0)
                        if attempt < 2 and (code in (0, 421, 450, 451, 454) or isinstance(smtp_err, smtplib.SMTPServerDisconnected)):
                            time.sleep(2.0 * (attempt + 1))
                            continue
                        raise
                if last_err:
                    raise last_err

                status = "SENT"
                logger.info(f"Live email dispatched successfully to {target_email} for AWB {awb_no} (Thread #{thread_seq})")
            except Exception as e:
                status = "FAILED"
                error_msg = str(e)
                logger.error(f"Live SMTP send failed to {target_email}: {e}")
        else:
            status = "SIMULATED"
            error_msg = "Dispatched to ledger queue (SMTP credentials not configured in settings)."
            logger.info(f"Simulated email dispatched to queue for {target_email} (AWB {awb_no}, Thread #{thread_seq})")

        # Persist in DB
        email_id = None
        if self.ledger:
            try:
                with self.ledger._get_connection() as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO email_notifications (
                            thread_id, thread_seq, message_id, in_reply_to, references_header,
                            awb_clean, awb_no, carrier_name, recipient, subject,
                            update_type, change_summary, body_text, body_html,
                            status, error_message, update_hash, sent_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            t_id,
                            thread_seq,
                            message_id,
                            in_reply_to,
                            references_header,
                            clean,
                            awb_no,
                            carrier_name,
                            target_email,
                            subject,
                            update_type,
                            change_summary,
                            body_text,
                            body_html,
                            status,
                            error_msg,
                            update_hash,
                            now_iso,
                        ),
                    )
                    conn.commit()
                    email_id = cur.lastrowid
            except Exception as e:
                logger.error(f"Failed to record email notification in DB: {e}")

        return {
            "id": email_id,
            "email_id": email_id,
            "thread_id": t_id,
            "thread_seq": thread_seq,
            "message_id": message_id,
            "in_reply_to": in_reply_to,
            "status": status,
            "recipient": target_email,
            "subject": subject,
            "awb_no": awb_no,
            "update_type": update_type,
            "change_summary": change_summary,
            "error_message": error_msg,
            "sent_at": now_iso,
        }

    def notify_if_updated_async(
        self,
        record: UnifiedTrackingRecord,
        prev_data: Optional[Dict[str, Any]] = None,
        discrepancy_msg: Optional[str] = None,
    ):
        """Asynchronously evaluates and dispatches email update in background thread."""
        t = threading.Thread(
            target=self._notify_worker,
            args=(record, prev_data, discrepancy_msg),
            daemon=True,
            name="EmailNotifierWorker",
        )
        t.start()

    def _notify_worker(
        self,
        record: UnifiedTrackingRecord,
        prev_data: Optional[Dict[str, Any]] = None,
        discrepancy_msg: Optional[str] = None,
    ):
        cfg = self.get_config()
        auto_send_enabled = bool(cfg.get("enabled", True))

        awb_clean = getattr(record, "awb_clean", None) or (record.awb or "").replace("-", "").replace(" ", "")
        awb_no = record.awb or record.raw_input
        new_status = (record.status or "").upper()

        if new_status in ("PENDING", "UNREACHABLE", "ERROR", "NOT_FOUND", "SKIPPED", "CANCELLED"):
            # Do not send spam emails for transient or unreachable stubs
            return

        # Determine update nature
        update_type = None
        change_summary = ""

        if discrepancy_msg and cfg.get("notify_on_discrepancy", True):
            update_type = "CARGO_DISCREPANCY"
            change_summary = f"Discrepancy: {discrepancy_msg}"
        elif prev_data:
            prev_status = (prev_data.get("status") or "").upper()
            prev_act = prev_data.get("latest_activity") or ""
            prev_flights = prev_data.get("flight_code") or ""
            new_act = record.latest_activity or ""
            new_flights = record.flight_details or ""

            if new_status == "DELIVERED" and prev_status != "DELIVERED" and cfg.get("notify_on_delivery", True):
                update_type = "DELIVERED"
                change_summary = "Shipment DELIVERED"
            elif new_status != prev_status and cfg.get("notify_on_status_change", True):
                update_type = "STATUS_CHANGE"
                change_summary = f"Status updated to {new_status} (from {prev_status})"
            elif new_act and new_act != "---" and new_act != prev_act and cfg.get("notify_on_status_change", True):
                update_type = "MILESTONE_UPDATE"
                change_summary = f"New Milestone: {new_act}"
            elif new_flights and new_flights != "---" and new_flights != prev_flights and cfg.get("notify_on_flight_schedule", True):
                update_type = "FLIGHT_SCHEDULE"
                change_summary = f"Flight Schedule Updated ({new_flights})"
        else:
            # First successful track
            if new_status == "DELIVERED" and cfg.get("notify_on_delivery", True):
                update_type = "DELIVERED"
                change_summary = "Shipment DELIVERED"
            elif cfg.get("notify_on_status_change", True):
                update_type = "INITIAL_TRACKING"
                change_summary = f"Initial tracking established: {new_status}"

        if not update_type:
            return

        # Anti-spam hash: prevents sending identical email repeatedly
        hash_src = f"{awb_clean}:{update_type}:{new_status}:{record.latest_activity}:{record.flight_details}"
        update_hash = hashlib.md5(hash_src.encode("utf-8")).hexdigest()

        # Check if already sent in DB
        if self.ledger:
            try:
                with self.ledger._get_connection() as conn:
                    existing = conn.execute(
                        "SELECT id FROM email_notifications WHERE update_hash = ?",
                        (update_hash,),
                    ).fetchone()
                    if existing:
                        logger.debug(f"Email notification already sent for hash {update_hash} ({awb_no})")
                        return
            except Exception as e:
                logger.warning(f"Could not check update_hash: {e}")

        # Resolve thread history for this AWB
        history = self.get_thread_history(awb_clean)
        thread_seq = len(history) + 1

        # Format and send email with thread history embedded
        content = self.generate_email_content(
            record=record,
            update_type=update_type,
            change_summary=change_summary,
            prev_data=prev_data,
            thread_history=history,
            thread_seq=thread_seq,
        )

        self.dispatch_email(
            awb_clean=awb_clean,
            awb_no=awb_no,
            carrier_name=record.carrier_name or "",
            subject=content["subject"],
            update_type=update_type,
            change_summary=change_summary,
            body_text=content["body_text"],
            body_html=content["body_html"],
            update_hash=update_hash,
            thread_seq=thread_seq,
            skip_smtp=not auto_send_enabled,
        )

    def get_thread_history(self, awb_clean: str) -> List[Dict[str, Any]]:
        """Retrieves chronological thread messages for an AWB."""
        if not self.ledger:
            return []
        clean = (awb_clean or "").replace("-", "").replace(" ", "").strip()
        t_id = f"th_{clean}"
        with self.ledger._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, thread_id, thread_seq, message_id, in_reply_to,
                       awb_clean, awb_no, carrier_name, recipient, subject,
                       update_type, change_summary, status, sent_at
                FROM email_notifications
                WHERE thread_id = ? OR awb_clean = ?
                ORDER BY id ASC
                """,
                (t_id, clean),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_email_threads(
        self,
        limit: int = 50,
        offset: int = 0,
        search: Optional[str] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Retrieves paginated grouped AWB email threads.
        Every update for a given AWB is consolidated into a single thread item.
        """
        if not self.ledger:
            return {"total_threads": 0, "threads": []}

        where_clauses = []
        params = []

        if search:
            q = f"%{search.strip()}%"
            where_clauses.append("(awb_no LIKE ? OR subject LIKE ? OR recipient LIKE ? OR carrier_name LIKE ?)")
            params.extend([q, q, q, q])

        if status and status.upper() != "ALL":
            where_clauses.append("status = ?")
            params.append(status.upper())

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        with self.ledger._get_connection() as conn:
            count_query = f"""
                SELECT COUNT(DISTINCT COALESCE(thread_id, 'th_' || awb_clean)) as cnt
                FROM email_notifications
                {where_sql}
            """
            total_threads = conn.execute(count_query, params).fetchone()["cnt"]

            thread_query = f"""
                SELECT 
                    COALESCE(thread_id, 'th_' || awb_clean) as thread_id,
                    awb_clean,
                    awb_no,
                    carrier_name,
                    recipient,
                    COUNT(*) as update_count,
                    MIN(sent_at) as first_sent_at,
                    MAX(sent_at) as latest_sent_at,
                    MAX(id) as latest_id
                FROM email_notifications
                {where_sql}
                GROUP BY COALESCE(thread_id, 'th_' || awb_clean)
                ORDER BY latest_id DESC
                LIMIT ? OFFSET ?
            """
            rows = conn.execute(thread_query, params + [limit, offset]).fetchall()
            threads = []

            for r in rows:
                t_dict = dict(r)
                latest_row = conn.execute(
                    "SELECT id, subject, update_type, change_summary, status, body_text FROM email_notifications WHERE id = ?",
                    (t_dict["latest_id"],)
                ).fetchone()

                if latest_row:
                    t_dict["latest_subject"] = latest_row["subject"]
                    t_dict["latest_update_type"] = latest_row["update_type"]
                    t_dict["latest_change_summary"] = latest_row["change_summary"]
                    t_dict["latest_status"] = latest_row["status"]

                updates = conn.execute(
                    """
                    SELECT id, thread_seq, update_type, change_summary, status, sent_at
                    FROM email_notifications
                    WHERE COALESCE(thread_id, 'th_' || awb_clean) = ?
                    ORDER BY id ASC
                    """,
                    (t_dict["thread_id"],)
                ).fetchall()
                t_dict["updates_timeline"] = [dict(u) for u in updates]
                threads.append(t_dict)

            stats = {
                "total_threads": total_threads,
                "total_emails": conn.execute("SELECT COUNT(*) as c FROM email_notifications").fetchone()["c"],
                "sent_count": conn.execute("SELECT COUNT(*) as c FROM email_notifications WHERE status = 'SENT'").fetchone()["c"],
                "simulated_count": conn.execute("SELECT COUNT(*) as c FROM email_notifications WHERE status = 'SIMULATED'").fetchone()["c"],
                "failed_count": conn.execute("SELECT COUNT(*) as c FROM email_notifications WHERE status = 'FAILED'").fetchone()["c"],
            }

        return {"total_threads": total_threads, "stats": stats, "threads": threads}

    def get_thread_by_id_or_awb(self, identifier: str) -> Optional[Dict[str, Any]]:
        """Retrieves complete conversation thread history and messages for an AWB."""
        if not self.ledger:
            return None

        clean = re.sub(r"[^0-9]", "", identifier).strip()
        t_id = identifier if identifier.startswith("th_") else f"th_{clean}"

        with self.ledger._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, thread_id, thread_seq, message_id, in_reply_to, references_header,
                       awb_clean, awb_no, carrier_name, recipient, subject, update_type,
                       change_summary, body_text, body_html, status, error_message, sent_at
                FROM email_notifications
                WHERE thread_id = ? OR awb_clean = ? OR awb_no = ?
                ORDER BY id ASC
                """,
                (t_id, clean, identifier)
            ).fetchall()

            if not rows:
                return None

            messages = [dict(r) for r in rows]
            first_msg = messages[0]
            latest_msg = messages[-1]

            return {
                "thread_id": t_id,
                "awb_no": latest_msg["awb_no"],
                "awb_clean": latest_msg["awb_clean"],
                "carrier_name": latest_msg["carrier_name"],
                "recipient": latest_msg["recipient"],
                "total_updates": len(messages),
                "first_sent_at": first_msg["sent_at"],
                "latest_sent_at": latest_msg["sent_at"],
                "latest_status": latest_msg["status"],
                "latest_subject": latest_msg["subject"],
                "messages": messages,
            }

    def get_email_logs(
        self,
        limit: int = 50,
        offset: int = 0,
        search: Optional[str] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Retrieves paginated email dispatch history."""
        if not self.ledger:
            return {"total": 0, "records": []}

        where_clauses = []
        params = []

        if search:
            q = f"%{search.strip()}%"
            where_clauses.append("(awb_no LIKE ? OR subject LIKE ? OR recipient LIKE ? OR carrier_name LIKE ?)")
            params.extend([q, q, q, q])

        if status and status.upper() != "ALL":
            where_clauses.append("status = ?")
            params.append(status.upper())

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        with self.ledger._get_connection() as conn:
            total = conn.execute(f"SELECT COUNT(*) as cnt FROM email_notifications {where_sql}", params).fetchone()["cnt"]

            query = f"""
                SELECT id, thread_id, thread_seq, message_id, in_reply_to,
                       awb_clean, awb_no, carrier_name, recipient, subject,
                       update_type, change_summary, status, error_message, sent_at
                FROM email_notifications
                {where_sql}
                ORDER BY id DESC
                LIMIT ? OFFSET ?
            """
            rows = conn.execute(query, params + [limit, offset]).fetchall()
            records = [dict(r) for r in rows]

            # Overall stats
            stats = {
                "total": total,
                "total_threads": conn.execute("SELECT COUNT(DISTINCT COALESCE(thread_id, 'th_' || awb_clean)) as c FROM email_notifications").fetchone()["c"],
                "sent_count": conn.execute("SELECT COUNT(*) as c FROM email_notifications WHERE status = 'SENT'").fetchone()["c"],
                "simulated_count": conn.execute("SELECT COUNT(*) as c FROM email_notifications WHERE status = 'SIMULATED'").fetchone()["c"],
                "failed_count": conn.execute("SELECT COUNT(*) as c FROM email_notifications WHERE status = 'FAILED'").fetchone()["c"],
            }

        return {"total": total, "stats": stats, "records": records}

    def get_email_by_id(self, email_id: int) -> Optional[Dict[str, Any]]:
        """Retrieves full details of a single email including HTML & text bodies."""
        if not self.ledger:
            return None
        with self.ledger._get_connection() as conn:
            row = conn.execute("SELECT * FROM email_notifications WHERE id = ?", (email_id,)).fetchone()
            return dict(row) if row else None

    def resend_email(self, email_id: int) -> Dict[str, Any]:
        """Re-dispatches an email by id."""
        email_rec = self.get_email_by_id(email_id)
        if not email_rec:
            return {"status": "error", "message": f"Email #{email_id} not found"}

        return self.dispatch_email(
            awb_clean=email_rec.get("awb_clean") or "",
            awb_no=email_rec.get("awb_no") or "",
            carrier_name=email_rec.get("carrier_name") or "",
            subject=email_rec.get("subject") or "",
            update_type=email_rec.get("update_type") or "RESEND",
            change_summary=f"Re-sent: {email_rec.get('change_summary') or ''}",
            body_text=email_rec.get("body_text") or "",
            body_html=email_rec.get("body_html") or "",
            recipient=email_rec.get("recipient"),
            thread_id=email_rec.get("thread_id"),
            thread_seq=email_rec.get("thread_seq"),
        )

    def send_update_for_awb(self, awb: str, recipient: Optional[str] = None) -> Dict[str, Any]:
        """Generates and dispatches the latest threaded tracking update for a given AWB from Master Ledger."""
        if not self.ledger:
            return {"status": "ERROR", "error": "Ledger not initialized"}
        clean = re.sub(r"[^0-9]", "", awb or "").strip()
        row = self.ledger.get_record_by_awb(clean)
        if not row:
            return {"status": "ERROR", "error": f"AWB '{awb}' not found in Master Ledger"}

        raw = {}
        if row.get("raw_payload_json"):
            try:
                raw = json.loads(row["raw_payload_json"])
            except Exception:
                raw = {}

        rec = UnifiedTrackingRecord(
            raw_input=row.get("awb_no") or awb,
            awb=row.get("awb_no") or awb,
            carrier_prefix=row.get("iata_prefix") or (clean[:3] if len(clean) >= 3 else "000"),
            carrier_name=row.get("carrier_name") or "Airline Carrier",
            origin=row.get("source") or "---",
            destination=row.get("destination") or "---",
            status=row.get("status") or "IN_TRANSIT",
            status_detail=row.get("status_detail") or "",
            latest_activity=row.get("latest_activity") or "",
            latest_location=row.get("latest_location") or "",
            flight_details=row.get("flight_code") or "",
            pieces=row.get("package_pieces"),
            weight=row.get("gross_weight") or "",
            raw_data=raw,
        )

        st_upper = (rec.status or "").upper()
        u_type = "DELIVERED" if st_upper == "DELIVERED" else "STATUS_CHANGE"
        summary = row.get("direction_transition") or f"Status: {rec.status}"
        content = self.generate_email_content(rec, u_type, summary)
        return self.dispatch_email(
            awb_clean=clean,
            awb_no=rec.awb,
            carrier_name=rec.carrier_name,
            subject=content["subject"],
            update_type=u_type,
            change_summary=summary,
            body_text=content["body_text"],
            body_html=content["body_html"],
            recipient=recipient,
            thread_id=f"th_{clean}",
        )

    def send_test_email(self, recipient: Optional[str] = None) -> Dict[str, Any]:
        """Dispatches a sample flight schedule update email in thread sequence."""
        cfg = self.get_config()
        target = recipient or cfg.get("recipient_email") or "kanha123raya@gmail.com"

        sample_record = UnifiedTrackingRecord(
            awb="077-59068973",
            raw_input="077-59068973",
            carrier_name="EgyptAir Cargo",
            carrier_code="MS",
            carrier_prefix="077",
            origin="DEL",
            destination="JNB",
            pieces=1,
            weight="120.0 kg",
            status="ARRIVED",
            status_detail="Shipment Arrived at Final Transit Hub",
            latest_activity="Flight MS0839 Arrived at JNB Airport",
            flight_details="MS5518 28 NOV 2026 DEL - CAI, MS0839 29 NOV 2026 CAI - JNB",
        )

        history = self.get_thread_history("07759068973")
        thread_seq = len(history) + 1

        content = self.generate_email_content(
            record=sample_record,
            update_type="FLIGHT_SCHEDULE",
            change_summary="Flight Schedule Confirmed (MS5518 DEL-CAI / MS0839 CAI-JNB)",
            thread_history=history,
            thread_seq=thread_seq,
        )

        return self.dispatch_email(
            awb_clean="07759068973",
            awb_no="077-59068973",
            carrier_name="EgyptAir Cargo",
            subject=content["subject"],
            update_type="FLIGHT_SCHEDULE",
            change_summary="Flight Schedule Confirmed (MS5518 DEL-CAI / MS0839 CAI-JNB)",
            body_text=content["body_text"],
            body_html=content["body_html"],
            recipient=target,
            thread_seq=thread_seq,
        )


email_service = EmailNotificationService()
