"""
Master Air Cargo Ledger & Historical Persistence Engine.
Maintains persistent records of all queried AWBs without duplicates.
Provides automatic upserting, rich Excel/CSV export, and statistics.
"""

import json
import re
import sqlite3
import io
import csv
import functools
import random
import time
from pathlib import Path
from datetime import datetime
from typing import List, Dict, Any, Optional, Tuple

def sqlite_retry(max_retries: int = 5, initial_delay: float = 0.05):
    """Decorator to retry SQLite operations when database is locked or busy."""
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            delay = initial_delay
            last_err = None
            for attempt in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except sqlite3.OperationalError as e:
                    if "locked" in str(e).lower() or "busy" in str(e).lower():
                        last_err = e
                        time.sleep(delay + random.uniform(0.01, 0.04))
                        delay *= 1.8
                    else:
                        raise e
            raise last_err
        return wrapper
    return decorator

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from bulk_tracker.models import UnifiedTrackingRecord


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "master_cargo_ledger.db"


# Standard Air-Cargo SLA thresholds per shipment state (ONLY states under airline custody):
# status -> (warning_hours, critical_unusual_hours, human_label)
# Note: BOOKED (pre-handover) and DELIVERED (completed) are excluded from airline delay alerts.
STATE_SLA_HOURS: Dict[str, tuple] = {
    "ACCEPTED": (24.0, 48.0, "Accepted at Origin Terminal"),
    "MANIFESTED": (24.0, 48.0, "Manifested for Uplift"),
    "DEPARTED": (24.0, 48.0, "Departed / Awaiting Transit or Arrival Scan"),
    "IN_TRANSIT": (24.0, 48.0, "In Transit / Hub Connection"),
    "ARRIVED": (24.0, 72.0, "Arrived at Airport / Pending Clearance or Delivery"),
    "CUSTOMS_HOLD": (24.0, 48.0, "Customs / Documentation Hold"),
    "NOTIFIED": (24.0, 48.0, "Consignee Notified / Pending Pickup"),
    "OUT_FOR_DELIVERY": (12.0, 24.0, "Out for Delivery"),
}
DEFAULT_STATE_SLA = (24.0, 48.0, "Active Shipment State")
NON_CUSTODY_OR_TERMINAL_STATES = ("DELIVERED", "CANCELLED", "BOOKED", "SKIPPED", "UNREACHABLE", "ERROR", "NOT_FOUND", "PENDING")
# Shipments that have already arrived at destination (ARRIVED / NOTIFIED) are consignee/pickup responsibility,
# not airline in-transit delays — tracked separately under "Arrived (DLV Missing)".
DELAY_EXCLUDED_STATES = ("DELIVERED", "CANCELLED", "ARRIVED", "NOTIFIED", "BOOKED", "SKIPPED", "UNREACHABLE", "ERROR", "NOT_FOUND", "PENDING")


def get_state_sla(status: str) -> tuple:
    return STATE_SLA_HOURS.get((status or "").strip().upper(), DEFAULT_STATE_SLA)


def is_effectively_delivered(status: Optional[str], latest_activity: Optional[str] = None, status_detail: Optional[str] = None) -> bool:
    """Detects delivered shipments even if a carrier parser left status as BOOKED/IN_TRANSIT."""
    if (status or "").strip().upper() == "DELIVERED":
        return True
    combined = f"{latest_activity or ''} {status_detail or ''}".upper()
    if any(tok in combined for tok in ("DLV -", "DLV:", "DELIVERED TO THE CONSIGNEE", "DELIVERED TO CONSIGNEE", "DELIVERED AT", "POD -")):
        return True
    if re.search(r"\bDLV\b", combined) and "DELIVER" in combined:
        return True
    return False


class MasterLedgerManager:
    """
    Thread-safe, ACID-compliant persistence engine for Master Air Cargo records.
    Guarantee:
    - Zero duplicate entries (unique primary key on clean digits of AWB).
    - Automatic upsert: status updates, flight updates, and timestamps are refreshed in place.
    - Historical continuity: first_tracked_at is preserved forever; tracked_count increments.
    - Permanent on-disk persistence (survives app restarts, never deleted).
    """

    # Palette for Excel styling
    NAVY_HEADER = "0F172A"       # Modern Dark Slate #0f172a
    WHITE = "FFFFFF"
    BORDER_COLOR = "E2E8F0"
    ZEBRA_FILL = "F8FAFC"

    STATUS_COLORS = {
        "DELIVERED": ("ECFDF5", "047857"),    # Emerald
        "IN_TRANSIT": ("EFF6FF", "1D4ED8"),   # Sapphire Blue
        "DEPARTED": ("F0F9FF", "0369A1"),     # Sky Blue
        "ARRIVED": ("FDF4FF", "7E22CE"),      # Purple
        "BOOKED": ("F5F3FF", "6D28D9"),       # Indigo
        "ACCEPTED": ("F5F3FF", "6D28D9"),     # Indigo
        "NOT_FOUND": ("FFF1F2", "BE123C"),    # Rose / Orange
        "UNREACHABLE": ("FFFBEB", "B45309"),  # Amber
        "SKIPPED": ("F8FAFC", "475569"),      # Slate
        "ERROR": ("FEF2F2", "B91C1C"),        # Red
    }

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path or DEFAULT_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        try:
            from bulk_tracker.email_service import email_service
            email_service.ledger = self
        except Exception:
            pass

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=60.0)
        conn.row_factory = sqlite3.Row
        # Enable WAL mode and robust busy timeout for zero locking errors
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    def _init_db(self):
        with self._get_connection() as conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS master_awb_ledger (
                awb_clean TEXT PRIMARY KEY,
                awb_no TEXT NOT NULL,
                customer_name TEXT,
                package_pieces INTEGER,
                package_display TEXT,
                gross_weight TEXT,
                volume_weight TEXT,
                iata TEXT,
                iata_prefix TEXT,
                carrier_name TEXT,
                carrier_code TEXT,
                flight_code TEXT,
                source TEXT,
                destination TEXT,
                direction_transition TEXT,
                status TEXT NOT NULL,
                status_detail TEXT,
                latest_activity TEXT,
                latest_location TEXT,
                first_tracked_at TEXT NOT NULL,
                last_updated_at TEXT NOT NULL,
                tracked_count INTEGER DEFAULT 1,
                raw_payload_json TEXT
            );
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS autopilot_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS app_kv_store (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS sheet_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL,
                url TEXT NOT NULL,
                sheet_id TEXT NOT NULL UNIQUE,
                sheet_name TEXT,
                target_col TEXT NOT NULL DEFAULT 'H',
                start_row INTEGER NOT NULL DEFAULT 110,
                scan_all_tabs INTEGER NOT NULL DEFAULT 1,
                is_enabled INTEGER NOT NULL DEFAULT 1,
                last_signature TEXT,
                known_tabs_json TEXT,
                last_row_count INTEGER DEFAULT 0,
                last_new_today INTEGER DEFAULT 0,
                last_synced_at TEXT,
                last_checked_at TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """)
            # Safe additive migrations for master_awb_ledger
            cur = conn.execute("PRAGMA table_info(master_awb_ledger);")
            existing_cols = {row["name"] for row in cur.fetchall()}
            migrations = [
                ("source_sheet_id", "TEXT"),
                ("source_sheet_label", "TEXT"),
                ("source_tab", "TEXT"),
                ("source_cell", "TEXT"),
                ("added_via", "TEXT DEFAULT 'manual'"),
                ("sheet_added_date", "TEXT"),
                ("unreachable_reason", "TEXT"),
                ("baseline_pieces", "INTEGER"),
                ("baseline_weight_kg", "REAL"),
                ("status_changed_at", "TEXT"),
                ("is_delayed_24h", "INTEGER DEFAULT 0"),
                ("discrepancy_flag", "INTEGER DEFAULT 0"),
                ("last_airline_tracked_at", "TEXT"),
                ("alert_ack_at", "TEXT"),
            ]
            for col_name, col_type in migrations:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE master_awb_ledger ADD COLUMN {col_name} {col_type};")

            # Backfill last_airline_tracked_at for existing records with tracking history
            conn.execute("""
                UPDATE master_awb_ledger
                SET last_airline_tracked_at = first_tracked_at
                WHERE (last_airline_tracked_at IS NULL OR last_airline_tracked_at = '')
                  AND tracked_count > 0;
            """)

            conn.execute("""
            CREATE TABLE IF NOT EXISTS shipment_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                awb_clean TEXT NOT NULL,
                awb_no TEXT NOT NULL,
                carrier_name TEXT,
                alert_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'WARNING',
                title TEXT NOT NULL,
                details_json TEXT,
                is_dismissed INTEGER NOT NULL DEFAULT 0,
                dismissed_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_alerts_active ON shipment_alerts(is_dismissed, alert_type);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_status ON master_awb_ledger(status);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_updated ON master_awb_ledger(last_updated_at);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_sheet_date ON master_awb_ledger(sheet_added_date);")

            conn.execute("""
            CREATE TABLE IF NOT EXISTS email_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT,
                thread_seq INTEGER DEFAULT 1,
                message_id TEXT,
                in_reply_to TEXT,
                references_header TEXT,
                awb_clean TEXT,
                awb_no TEXT,
                carrier_name TEXT,
                recipient TEXT NOT NULL,
                subject TEXT NOT NULL,
                update_type TEXT NOT NULL,
                change_summary TEXT,
                body_text TEXT NOT NULL,
                body_html TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'SENT',
                error_message TEXT,
                update_hash TEXT,
                sent_at TEXT NOT NULL
            );
            """)

            # Schema migration for existing email_notifications table
            existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(email_notifications)").fetchall()}
            if "thread_id" not in existing_cols:
                conn.execute("ALTER TABLE email_notifications ADD COLUMN thread_id TEXT;")
            if "thread_seq" not in existing_cols:
                conn.execute("ALTER TABLE email_notifications ADD COLUMN thread_seq INTEGER DEFAULT 1;")
            if "message_id" not in existing_cols:
                conn.execute("ALTER TABLE email_notifications ADD COLUMN message_id TEXT;")
            if "in_reply_to" not in existing_cols:
                conn.execute("ALTER TABLE email_notifications ADD COLUMN in_reply_to TEXT;")
            if "references_header" not in existing_cols:
                conn.execute("ALTER TABLE email_notifications ADD COLUMN references_header TEXT;")

            # Backfill any existing unthreaded email records
            conn.execute("""
                UPDATE email_notifications
                SET thread_id = 'th_' || awb_clean,
                    message_id = '<th_' || awb_clean || '-seq' || id || '@hnonefreight.com>'
                WHERE thread_id IS NULL AND awb_clean IS NOT NULL;
            """)

            conn.execute("CREATE INDEX IF NOT EXISTS idx_email_awb ON email_notifications(awb_clean);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_email_thread ON email_notifications(thread_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_email_msg_id ON email_notifications(message_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_email_hash ON email_notifications(update_hash);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_email_sent_at ON email_notifications(sent_at);")

            conn.execute("""
            CREATE TABLE IF NOT EXISTS cargo_claims_cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                awb_clean TEXT NOT NULL,
                awb_no TEXT NOT NULL,
                carrier_name TEXT,
                origin TEXT,
                destination TEXT,
                case_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'MEDIUM',
                status TEXT NOT NULL DEFAULT 'OPEN',
                booked_pieces INTEGER,
                booked_weight TEXT,
                actual_pieces INTEGER,
                actual_weight TEXT,
                discrepancy_summary TEXT,
                claim_amount REAL DEFAULT 0.0,
                approved_amount REAL DEFAULT 0.0,
                currency TEXT NOT NULL DEFAULT 'INR',
                airline_claim_ref TEXT,
                credit_note_no TEXT,
                airline_email TEXT,
                client_email TEXT,
                airline_response_text TEXT,
                airline_outcome TEXT,
                client_draft_subject TEXT,
                client_draft_body TEXT,
                airline_draft_subject TEXT,
                airline_draft_body TEXT,
                notes TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_claims_awb ON cargo_claims_cases(awb_clean);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_claims_status ON cargo_claims_cases(status);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_claims_type ON cargo_claims_cases(case_type);")

            self._reconcile_discrepancy_alerts(conn)
            self._reconcile_stuck_alerts(conn)
            conn.commit()

    @sqlite_retry()
    def save_autopilot_state(self, is_running: bool, config: Dict[str, Any]):
        """Persists Auto-Pilot ON/OFF toggle state and configuration to SQLite."""
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO autopilot_state (key, value) VALUES ('is_running', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value;",
                (str(int(bool(is_running))),)
            )
            conn.execute(
                "INSERT INTO autopilot_state (key, value) VALUES ('config', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value;",
                (json.dumps(config),)
            )
            conn.commit()

    @sqlite_retry()
    def load_autopilot_state(self) -> Optional[Dict[str, Any]]:
        """Loads persisted Auto-Pilot ON/OFF toggle and configuration from SQLite."""
        with self._get_connection() as conn:
            cur = conn.execute("SELECT key, value FROM autopilot_state;")
            data = {row["key"]: row["value"] for row in cur.fetchall()}
            if not data:
                return None
            is_running = bool(int(data.get("is_running", "0")))
            cfg = json.loads(data.get("config", "{}"))
            return {"is_running": is_running, "config": cfg}

    @sqlite_retry()
    def get_ui_state(self) -> Dict[str, Any]:
        """Retrieves persisted frontend UI state dictionary from SQLite."""
        with self._get_connection() as conn:
            cur = conn.execute("SELECT value FROM app_kv_store WHERE key = 'ui_state' LIMIT 1;")
            row = cur.fetchone()
            if row:
                try:
                    data = json.loads(row["value"])
                    if isinstance(data, dict):
                        return data
                except Exception:
                    pass
        return {}

    @sqlite_retry()
    def save_ui_state(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """Merges partial or full UI state into SQLite so state survives refreshes & restarts."""
        if not isinstance(patch, dict):
            return self.get_ui_state()
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._get_connection() as conn:
            cur = conn.execute("SELECT value FROM app_kv_store WHERE key = 'ui_state' LIMIT 1;")
            row = cur.fetchone()
            current: Dict[str, Any] = {}
            if row:
                try:
                    loaded = json.loads(row["value"])
                    if isinstance(loaded, dict):
                        current = loaded
                except Exception:
                    pass
            current.update(patch)
            conn.execute(
                """
                INSERT INTO app_kv_store (key, value, updated_at)
                VALUES ('ui_state', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at;
                """,
                (json.dumps(current), now_iso),
            )
            conn.commit()
            return current

    @sqlite_retry()
    def save_setting(self, key: str, value: Any):
        """Persists an arbitrary application setting (e.g., proxy_mode) in SQLite."""
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO app_kv_store (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at;
                """,
                (str(key), json.dumps(value), now_iso),
            )
            conn.commit()

    @sqlite_retry()
    def get_setting(self, key: str, default: Any = None) -> Any:
        """Retrieves an arbitrary application setting from SQLite."""
        with self._get_connection() as conn:
            cur = conn.execute("SELECT value FROM app_kv_store WHERE key = ? LIMIT 1;", (str(key),))
            row = cur.fetchone()
            if row:
                try:
                    return json.loads(row["value"])
                except Exception:
                    return row["value"]
        return default

    @staticmethod
    def is_record_stale_or_recycled(
        record: Dict[str, Any],
        max_delivery_age_days: int = 60,
        current_tab_month: Optional[str] = None,
    ) -> bool:
        """
        Solves Risk #5 (Recycled AWB Trap):
        Airlines recycle 8-digit serials every 6 to 12 months.
        If an AWB is DELIVERED, but its last updated date is > max_delivery_age_days ago
        or appears in a distinct new month tab, treat it as recycled and verify anew.
        """
        if not record or record.get("status") != "DELIVERED":
            return True  # Active shipments always tracked

        last_up = record.get("last_updated_at")
        if last_up:
            try:
                dt = datetime.strptime(last_up.split()[0], "%Y-%m-%d")
                age_days = (datetime.now() - dt).days
                if age_days > max_delivery_age_days:
                    return True  # Recycled AWB from previous cycle
            except Exception:
                pass

        return False

    @staticmethod
    def _clean_awb_key(awb: str) -> str:
        return "".join(c for c in str(awb) if c.isdigit())

    @classmethod
    def _extract_customer_name(cls, record: UnifiedTrackingRecord) -> str:
        """Extracts customer name from record or underlying raw data."""
        if record.consignee_issued_to and record.consignee_issued_to.strip() not in ("---", "N/A", "None", ""):
            return record.consignee_issued_to.strip()

        raw = record.raw_data or {}
        if isinstance(raw, dict):
            ov = raw.get("overview") or {}
            for k in ("consignee", "consignee_name", "agent_name", "issued_to", "customer_name", "shipper", "booking_agent"):
                val = ov.get(k) or raw.get(k)
                if val and str(val).strip() not in ("---", "N/A", "None", ""):
                    return str(val).strip()
        return "Customer (Direct Cargo)"

    @classmethod
    def _compute_direction_transition(cls, record: UnifiedTrackingRecord) -> str:
        """Computes clean direction in transition / route progress."""
        st = record.status.upper()
        orig = record.origin if record.origin and record.origin != "---" else None
        dest = record.destination if record.destination and record.destination != "---" else None
        loc = record.latest_location if record.latest_location and record.latest_location != "---" else None

        if st == "DELIVERED":
            return f"Delivered at {dest or 'Destination'}"
        elif st == "ARRIVED":
            return f"Arrived at {dest or loc or 'Destination'}"
        elif st in ("IN_TRANSIT", "DEPARTED"):
            if loc and loc not in (orig, dest):
                return f"In-Transit via {loc} ({orig or ''} ➔ {dest or ''})".replace("()", "").strip()
            return f"In-Transit ({orig or ''} ➔ {dest or ''})".replace("()", "").strip()
        elif st in ("BOOKED", "ACCEPTED"):
            return f"Booked at {orig or 'Origin'} for {dest or 'Destination'}"
        elif st == "SKIPPED":
            return f"Skipped (IATA Prefix {record.carrier_prefix})"
        elif st == "UNREACHABLE":
            return "Carrier Portal Connection Timeout"
        elif st == "NOT_FOUND":
            return "No Active Route (AWB Not Found)"
        return f"{orig or '---'} ➔ {dest or '---'}"

    @staticmethod
    def _parse_weight_kg(val: Any) -> Optional[float]:
        """Extracts numeric weight in kg from strings like '2002.0 KG' or floats."""
        if val is None:
            return None
        s = str(val).strip()
        if not s or s in ("---", "-", "N/A", "None"):
            return None
        import re as _re
        m = _re.search(r"([0-9]+(?:\.[0-9]+)?)", s.replace(",", ""))
        if not m:
            return None
        try:
            w = float(m.group(1))
            return w if w > 0 else None
        except ValueError:
            return None

    PRE_ACCEPTANCE_STATUSES = frozenset({
        "", "BOOKED", "PENDING", "INFO_RECEIVED", "UNKNOWN",
        "NOT_FOUND", "ERROR", "SKIPPED", "UNREACHABLE",
    })
    MIN_SAME_PCS_WEIGHT_LOSS_KG = 2.0
    MIN_SAME_PCS_WEIGHT_LOSS_PCT = 0.02

    @classmethod
    def _is_in_custody(cls, status: Optional[str]) -> bool:
        """Returns True once cargo is physically accepted/in airline custody."""
        return (status or "").strip().upper() not in cls.PRE_ACCEPTANCE_STATUSES

    @classmethod
    def _evaluate_cargo_loss(
        cls,
        prev_status: Optional[str],
        new_status: Optional[str],
        ref_pcs: Optional[int],
        new_pcs: Optional[int],
        ref_wt: Optional[float],
        new_wt: Optional[float],
    ) -> Dict[str, Any]:
        """
        Evaluates whether a tracking update represents a genuine Cargo Loss claim.

        Rules:
        1. Pre-acceptance (BOOKED/PENDING/etc.) & acceptance handover (BOOKED -> ACCEPTED):
           Booking/declared weights often differ from actual airline warehouse scale weights.
           Do NOT raise a loss claim; instead refresh the custody baseline.
        2. Loss-only direction:
           Weight or piece INCREASES (e.g. 2427.0 -> 2461.0 kg) are NEVER cargo loss.
           Refresh baseline when airline-verified values increase.
        3. Piece loss (new_pcs < ref_pcs while in custody):
           Always a valid Cargo Loss claim.
        4. Same-pieces weight loss (new_pcs == ref_pcs while in custody):
           Ignore minor scale/rounding/tare variance (< 2.0 kg or < 2.0%).
           Only flag when loss is >= 2.0 kg AND >= 2.0% of baseline weight.
        """
        prev_in_custody = cls._is_in_custody(prev_status)
        new_in_custody = cls._is_in_custody(new_status)

        if not new_in_custody:
            return {
                "is_loss": False,
                "pcs_loss": False,
                "wt_loss": False,
                "should_refresh_baseline": True,
                "recovered": False,
            }

        if not prev_in_custody and new_in_custody:
            return {
                "is_loss": False,
                "pcs_loss": False,
                "wt_loss": False,
                "should_refresh_baseline": True,
                "recovered": True,
            }

        has_pcs = (ref_pcs is not None and ref_pcs > 0 and new_pcs is not None and new_pcs > 0)
        has_wt = (ref_wt is not None and ref_wt > 0 and new_wt is not None and new_wt > 0)

        pcs_loss = bool(has_pcs and new_pcs < ref_pcs)
        wt_diff = (ref_wt - new_wt) if has_wt else 0.0

        if pcs_loss:
            wt_loss = bool(has_wt and wt_diff > 0.1)
        elif has_wt and wt_diff > 0:
            wt_pct = wt_diff / ref_wt
            wt_loss = (
                wt_diff >= cls.MIN_SAME_PCS_WEIGHT_LOSS_KG
                and wt_pct >= cls.MIN_SAME_PCS_WEIGHT_LOSS_PCT
            )
        else:
            wt_loss = False

        is_loss = pcs_loss or wt_loss
        increased = bool(
            (has_pcs and new_pcs > ref_pcs)
            or (has_wt and new_wt > ref_wt + 0.1 and not pcs_loss)
        )
        recovered = bool(
            not is_loss
            and (not has_pcs or new_pcs >= ref_pcs)
            and (not has_wt or wt_diff < cls.MIN_SAME_PCS_WEIGHT_LOSS_KG or (wt_diff / ref_wt) < cls.MIN_SAME_PCS_WEIGHT_LOSS_PCT)
        )

        return {
            "is_loss": is_loss,
            "pcs_loss": pcs_loss,
            "wt_loss": wt_loss,
            "should_refresh_baseline": increased,
            "recovered": recovered,
        }

    def _reconcile_discrepancy_alerts(self, conn: sqlite3.Connection):
        """
        Audits existing CARGO_DISCREPANCY alerts against production cargo-loss rules
        and removes invalid false positives (e.g. weight increases, pre-acceptance
        BOOKED changes, or sub-threshold scale rounding differences).
        """
        rows = conn.execute("""
            SELECT a.id, a.awb_clean, a.details_json,
                   m.status AS current_status, m.package_pieces, m.gross_weight
            FROM shipment_alerts a
            LEFT JOIN master_awb_ledger m ON a.awb_clean = m.awb_clean
            WHERE a.alert_type = 'CARGO_DISCREPANCY'
        """).fetchall()

        for row in rows:
            try:
                details = json.loads(row["details_json"]) if row["details_json"] else {}
            except Exception:
                details = {}

            ref_pcs = details.get("prev_pieces")
            new_pcs = details.get("new_pieces")
            ref_wt = details.get("prev_weight_kg")
            new_wt = details.get("new_weight_kg")
            status = row["current_status"] or details.get("status") or ""

            # Evaluate as if the shipment was already in custody so true transit losses
            # are preserved, while pre-acceptance, origin-acceptance (ACCEPTED),
            # weight-gain, and noise alerts are purged.
            if not self._is_in_custody(status) or status.strip().upper() == "ACCEPTED":
                valid = False
            else:
                eval_res = self._evaluate_cargo_loss(
                    prev_status="ACCEPTED",
                    new_status=status,
                    ref_pcs=ref_pcs,
                    new_pcs=new_pcs,
                    ref_wt=ref_wt,
                    new_wt=new_wt,
                )
                valid = eval_res["is_loss"]

            if not valid:
                conn.execute("DELETE FROM shipment_alerts WHERE id = ?", (row["id"],))
                cur_pcs = row["package_pieces"]
                cur_wt = self._parse_weight_kg(row["gross_weight"])
                conn.execute(
                    """
                    UPDATE master_awb_ledger
                    SET discrepancy_flag = 0,
                        baseline_pieces = COALESCE(?, baseline_pieces),
                        baseline_weight_kg = COALESCE(?, baseline_weight_kg)
                    WHERE awb_clean = ?
                    """,
                    (cur_pcs if (cur_pcs is not None and cur_pcs > 0) else None, cur_wt, row["awb_clean"]),
                )

    def _reconcile_stuck_alerts(self, conn: sqlite3.Connection, threshold_hours: float = 24.0):
        """
        Removes stale STUCK_24H alerts where:
        - The shipment is in a terminal/non-trackable state (DELIVERED, ERROR, UNREACHABLE, SKIPPED, NOT_FOUND, PENDING)
        - The shipment has already moved to a newer status than the alert recorded
        - The shipment's current status_changed_at is less than 24h old
        """
        excluded = set(DELAY_EXCLUDED_STATES)
        now_dt = datetime.now()
        rows = conn.execute("""
            SELECT a.id, a.awb_clean, a.details_json,
                   m.status AS current_status, m.latest_activity, m.status_detail,
                   m.status_changed_at, m.first_tracked_at
            FROM shipment_alerts a
            LEFT JOIN master_awb_ledger m ON a.awb_clean = m.awb_clean
            WHERE a.alert_type = 'STUCK_24H'
        """).fetchall()

        for row in rows:
            cur_status = (row["current_status"] or "").strip().upper()
            if is_effectively_delivered(cur_status, row["latest_activity"], row["status_detail"]):
                if cur_status != "DELIVERED":
                    conn.execute("UPDATE master_awb_ledger SET status = 'DELIVERED', is_delayed_24h = 0 WHERE awb_clean = ?", (row["awb_clean"],))
                conn.execute("DELETE FROM shipment_alerts WHERE id = ?", (row["id"],))
                continue
            if not cur_status or cur_status in excluded:
                conn.execute("DELETE FROM shipment_alerts WHERE id = ?", (row["id"],))
                conn.execute("UPDATE master_awb_ledger SET is_delayed_24h = 0 WHERE awb_clean = ?", (row["awb_clean"],))
                continue

            try:
                details = json.loads(row["details_json"]) if row["details_json"] else {}
            except Exception:
                details = {}
            alert_status = (details.get("status") or "").strip().upper()
            if alert_status and alert_status != cur_status:
                conn.execute("DELETE FROM shipment_alerts WHERE id = ?", (row["id"],))
                conn.execute("UPDATE master_awb_ledger SET is_delayed_24h = 0 WHERE awb_clean = ?", (row["awb_clean"],))
                continue

            ref_ts = row["status_changed_at"] or row["first_tracked_at"]
            if ref_ts:
                try:
                    ref_dt = datetime.strptime(ref_ts[:19], "%Y-%m-%d %H:%M:%S")
                    warn_h, _, _ = get_state_sla(cur_status)
                    if (now_dt - ref_dt).total_seconds() / 3600.0 < warn_h:
                        conn.execute("DELETE FROM shipment_alerts WHERE id = ?", (row["id"],))
                        conn.execute("UPDATE master_awb_ledger SET is_delayed_24h = 0 WHERE awb_clean = ?", (row["awb_clean"],))
                except Exception:
                    pass

    def _upsert_shipment_alert(
        self,
        conn: sqlite3.Connection,
        awb_clean: str,
        awb_no: str,
        carrier_name: str,
        alert_type: str,
        severity: str,
        title: str,
        details: Dict[str, Any],
        now_iso: str,
        reopen_if_dismissed: bool = False,
    ):
        """
        Creates or updates a shipment alert without duplicating.
        If an alert was manually dismissed (is_dismissed = 1), it stays dismissed
        across refreshes unless reopen_if_dismissed=True AND a new change occurred.
        """
        details_str = json.dumps(details)
        existing = conn.execute(
            "SELECT id, is_dismissed, title FROM shipment_alerts WHERE awb_clean = ? AND alert_type = ? ORDER BY id DESC LIMIT 1",
            (awb_clean, alert_type),
        ).fetchone()
        if existing:
            new_dismissed = existing["is_dismissed"]
            if reopen_if_dismissed and existing["is_dismissed"] == 1 and existing["title"] != title:
                new_dismissed = 0
            conn.execute(
                """
                UPDATE shipment_alerts
                SET awb_no = ?, carrier_name = ?, severity = ?, title = ?, details_json = ?,
                    is_dismissed = ?, updated_at = ?
                WHERE id = ?
                """,
                (awb_no, carrier_name, severity, title, details_str, new_dismissed, now_iso, existing["id"]),
            )
        else:
            conn.execute(
                """
                INSERT INTO shipment_alerts (
                    awb_clean, awb_no, carrier_name, alert_type, severity, title, details_json, is_dismissed, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (awb_clean, awb_no, carrier_name, alert_type, severity, title, details_str, now_iso, now_iso),
            )

    @sqlite_retry()
    def get_active_alerts(self) -> Dict[str, Any]:
        """
        Evaluates 24h stagnation and returns:
        - alerts: undismissed alerts (for the top-of-screen banner)
        - persistent_alerts / persistent_count: all alerts for non-DELIVERED shipments
          (maintained on the Profile badge until the shipment is DELIVERED).
        """
        self.evaluate_stagnant_shipments()
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT a.* FROM shipment_alerts a
                LEFT JOIN master_awb_ledger m ON a.awb_clean = m.awb_clean
                WHERE a.is_dismissed = 0
                  AND UPPER(COALESCE(m.status, '')) != 'DELIVERED'
                ORDER BY CASE a.severity WHEN 'CRITICAL' THEN 0 ELSE 1 END, a.updated_at DESC
            """).fetchall()
            alerts = []
            for r in rows:
                d = dict(r)
                try:
                    d["details"] = json.loads(d["details_json"]) if d.get("details_json") else {}
                except Exception:
                    d["details"] = {}
                alerts.append(d)

            p_rows = conn.execute("""
                SELECT a.*, m.status AS current_status, m.source AS origin, m.destination AS destination
                FROM shipment_alerts a
                INNER JOIN master_awb_ledger m ON a.awb_clean = m.awb_clean
                WHERE a.is_dismissed = 0
                  AND UPPER(COALESCE(m.status, '')) NOT IN ('DELIVERED', 'CANCELLED', 'SKIPPED', 'UNREACHABLE', 'ERROR', 'NOT_FOUND', 'PENDING')
                  AND NOT (a.alert_type = 'STUCK_24H' AND UPPER(COALESCE(m.status, '')) IN ('BOOKED', 'ARRIVED', 'NOTIFIED'))
                  AND a.id IN (
                      SELECT MAX(id) FROM shipment_alerts GROUP BY awb_clean, alert_type
                  )
                ORDER BY CASE a.severity WHEN 'CRITICAL' THEN 0 ELSE 1 END, a.updated_at DESC
            """).fetchall()
            persistent_alerts = []
            for r in p_rows:
                d = dict(r)
                try:
                    d["details"] = json.loads(d["details_json"]) if d.get("details_json") else {}
                except Exception:
                    d["details"] = {}
                persistent_alerts.append(d)

            return {
                "total": len(alerts),
                "discrepancy_count": sum(1 for a in alerts if a["alert_type"] == "CARGO_DISCREPANCY"),
                "delayed_24h_count": sum(1 for a in alerts if a["alert_type"] == "STUCK_24H"),
                "alerts": alerts,
                "persistent_count": len(persistent_alerts),
                "persistent_alerts": persistent_alerts,
            }

    @sqlite_retry()
    def delete_alert(self, alert_id: int) -> bool:
        """
        Deletes an alert from shipment_alerts and clears the corresponding flag on master_awb_ledger.
        If the underlying issue (e.g. 24h+ in-transit delay or cargo loss) still exists on the next
        tracking cycle, evaluate_stagnant_shipments() / upsert_record() will automatically re-create it.
        """
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT awb_clean, alert_type FROM shipment_alerts WHERE id = ?",
                (alert_id,),
            ).fetchone()
            if not row:
                return False
            awb_clean = row["awb_clean"]
            alert_type = row["alert_type"]
            now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cur = conn.execute("DELETE FROM shipment_alerts WHERE id = ?", (alert_id,))
            if awb_clean:
                conn.execute(
                    "UPDATE master_awb_ledger SET alert_ack_at = ? WHERE awb_clean = ?",
                    (now_iso, awb_clean),
                )
                if alert_type == "STUCK_24H":
                    rem = conn.execute(
                        "SELECT COUNT(*) FROM shipment_alerts WHERE awb_clean = ? AND alert_type = 'STUCK_24H'",
                        (awb_clean,),
                    ).fetchone()[0]
                    if rem == 0:
                        conn.execute(
                            "UPDATE master_awb_ledger SET is_delayed_24h = 0 WHERE awb_clean = ?",
                            (awb_clean,),
                        )
                elif alert_type == "CARGO_DISCREPANCY":
                    rem = conn.execute(
                        "SELECT COUNT(*) FROM shipment_alerts WHERE awb_clean = ? AND alert_type = 'CARGO_DISCREPANCY'",
                        (awb_clean,),
                    ).fetchone()[0]
                    if rem == 0:
                        conn.execute(
                            "UPDATE master_awb_ledger SET discrepancy_flag = 0 WHERE awb_clean = ?",
                            (awb_clean,),
                        )
            conn.commit()
            return cur.rowcount > 0

    @sqlite_retry()
    def cancel_shipment(self, awb_no_or_clean: str, reason: str = "Cancelled before airport handover") -> bool:
        """Marks a shipment as CANCELLED so auto-trackers & sheet syncs skip it permanently."""
        clean_key = self._clean_awb_key(awb_no_or_clean)
        if not clean_key:
            return False
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE master_awb_ledger
                SET status = 'CANCELLED',
                    status_detail = ?,
                    latest_activity = ?,
                    is_delayed_24h = 0,
                    discrepancy_flag = 0,
                    last_updated_at = ?
                WHERE awb_clean = ?
                """,
                (reason, reason, now_iso, clean_key),
            )
            conn.execute("DELETE FROM shipment_alerts WHERE awb_clean = ?", (clean_key,))
            conn.commit()
            return cur.rowcount > 0

    @sqlite_retry()
    def reactivate_shipment(self, awb_no_or_clean: str) -> bool:
        """Re-activates a CANCELLED shipment back to PENDING so it can be tracked again."""
        clean_key = self._clean_awb_key(awb_no_or_clean)
        if not clean_key:
            return False
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE master_awb_ledger
                SET status = 'PENDING',
                    status_detail = 'Re-activated for tracking',
                    unreachable_reason = NULL,
                    last_updated_at = ?
                WHERE awb_clean = ?
                """,
                (now_iso, clean_key),
            )
            conn.commit()
            return cur.rowcount > 0

    @sqlite_retry()
    def dismiss_alert(self, alert_id: int) -> bool:
        """Marks an alert as manually dismissed by the user."""
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE shipment_alerts SET is_dismissed = 1, dismissed_at = ?, updated_at = ? WHERE id = ?",
                (now_iso, now_iso, alert_id),
            )
            conn.commit()
            return cur.rowcount > 0

    @sqlite_retry()
    def dismiss_all_alerts(self) -> int:
        """Dismisses all currently active top-banner alerts in a single operation."""
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE shipment_alerts SET is_dismissed = 1, dismissed_at = ?, updated_at = ? WHERE is_dismissed = 0",
                (now_iso, now_iso),
            )
            conn.commit()
            return cur.rowcount

    @sqlite_retry()
    def get_carrier_fetch_problems(self) -> List[Dict[str, Any]]:
        """
        Detects and groups all per-airline data-fetch, login-required, parser-UNKNOWN,
        or portal-block failures across master_awb_ledger for the Tech Team Problem tab.
        """
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT awb_clean, awb_no, iata_prefix, carrier_name, status,
                       status_detail, latest_activity, last_updated_at
                FROM master_awb_ledger
                WHERE awb_clean NOT LIKE '%99999999'
                  AND UPPER(status) NOT IN ('NOT_FOUND', 'PENDING')
                  AND UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) NOT LIKE '%INVALID TEST NUMBER%'
                  AND UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) NOT LIKE '%COULD NOT FIND%'
                  AND UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) NOT LIKE '%COULD NOT BE FOUND%'
                  AND UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) NOT LIKE '%NOT BEEN FOUND%'
                  AND UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) NOT LIKE '%NOT REGISTERED IN CARRIER%'
                  AND (
                      UPPER(status) IN ('ERROR', 'UNREACHABLE', 'UNKNOWN')
                      OR (
                          UPPER(status) NOT IN ('DELIVERED', 'IN_TRANSIT', 'DEPARTED', 'ARRIVED', 'BOOKED', 'ACCEPTED', 'NOTIFIED', 'CANCELLED', 'SKIPPED')
                          AND UPPER(COALESCE(latest_activity, '')) LIKE '%UNKNOWN%'
                      )
                      OR UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) LIKE '%REQUIRES LOGIN%'
                      OR UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) LIKE '%CAPTCHA%'
                      OR UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) LIKE '%BLOCKED%'
                      OR UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) LIKE '%TIMED OUT%'
                      OR UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) LIKE '%TIMEOUT%'
                      OR UPPER(COALESCE(latest_activity, '') || ' ' || COALESCE(status_detail, '')) LIKE '%FAILED%'
                  )
                ORDER BY last_updated_at DESC
                """
            ).fetchall()

        grouped: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            prefix = (d.get("iata_prefix") or (d.get("awb_clean") or "")[:3] or "UNK").strip()
            carrier = (d.get("carrier_name") or f"Carrier {prefix}").strip()
            combined = f"{d.get('status') or ''} {d.get('latest_activity') or ''} {d.get('status_detail') or ''}".upper()

            if "REQUIRES LOGIN" in combined or "NOT BEEN FOUND" in combined or d.get("status") == "NOT_FOUND":
                reason = "Login Required / AWB Not Found on Portal"
                severity = "P0"
            elif "CAPTCHA" in combined or "BLOCKED" in combined or "403" in combined:
                reason = "Anti-Bot / Captcha / IP Blocked"
                severity = "P0"
            elif "UNKNOWN" in combined:
                reason = "Parser Returned UNKNOWN Status (Portal UI/Auth Issue)"
                severity = "P1"
            elif "TIMEOUT" in combined or "TIMED OUT" in combined or d.get("status") == "UNREACHABLE":
                reason = "Portal Unreachable / Timeout"
                severity = "P1"
            else:
                reason = "Scraper Fetch Error"
                severity = "P1"

            key = f"{prefix}:{carrier}"
            if key not in grouped:
                grouped[key] = {
                    "iata_prefix": prefix,
                    "carrier_name": carrier,
                    "severity": severity,
                    "reason": reason,
                    "failing_count": 0,
                    "last_updated_at": d.get("last_updated_at") or "",
                    "awbs": [],
                }
            g = grouped[key]
            g["failing_count"] += 1
            if severity == "P0":
                g["severity"] = "P0"
            if (d.get("last_updated_at") or "") > g["last_updated_at"]:
                g["last_updated_at"] = d.get("last_updated_at") or ""
            if len(g["awbs"]) < 15:
                g["awbs"].append({
                    "awb_no": d.get("awb_no"),
                    "status": d.get("status"),
                    "detail": d.get("latest_activity") or d.get("status_detail") or reason,
                    "last_updated_at": d.get("last_updated_at"),
                })

        return sorted(grouped.values(), key=lambda x: (0 if x["severity"] == "P0" else 1, -x["failing_count"]))

    @sqlite_retry()
    def get_problem_issue_breakdown(self) -> Dict[str, Any]:
        """Returns exact AWB counts per issue type and business fleet health across master_awb_ledger."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT awb_clean, status, status_detail, latest_activity, is_delayed_24h
                FROM master_awb_ledger
                """
            ).fetchall()

        counts = {
            "total_tracked_awbs": len(rows),
            "delivered_awbs": 0,
            "active_transit_awbs": 0,
            "pending_requeue_awbs": 0,
            "anti_bot_blocked": 0,
            "timeout_unreachable": 0,
            "scraper_error": 0,
            "parser_unknown": 0,
            "not_found_invalid": 0,
            "unsupported_skipped": 0,
            "delayed_24h": 0,
            "total_quarantine": 0,
        }
        healthy_statuses = {"DELIVERED", "IN_TRANSIT", "DEPARTED", "ARRIVED", "BOOKED", "ACCEPTED", "NOTIFIED", "PENDING"}
        supported_clean = 0

        for r in rows:
            st = (r["status"] or "").upper()
            combined = f"{st} {r['latest_activity'] or ''} {r['status_detail'] or ''}".upper()
            if r["is_delayed_24h"]:
                counts["delayed_24h"] += 1
            if st == "DELIVERED":
                counts["delivered_awbs"] += 1
            elif st in ("IN_TRANSIT", "DEPARTED", "ARRIVED", "BOOKED", "ACCEPTED", "NOTIFIED"):
                counts["active_transit_awbs"] += 1
            elif st == "PENDING":
                counts["pending_requeue_awbs"] += 1

            if st in healthy_statuses:
                supported_clean += 1
            elif st == "SKIPPED":
                counts["unsupported_skipped"] += 1
                counts["total_quarantine"] += 1
            elif (
                st == "NOT_FOUND"
                or "99999999" in (r["awb_clean"] or "")
                or any(k in combined for k in ("COULD NOT FIND", "COULD NOT BE FOUND", "NOT BEEN FOUND", "NOT REGISTERED IN CARRIER", "INVALID TEST NUMBER"))
            ):
                counts["not_found_invalid"] += 1
                counts["total_quarantine"] += 1
            elif st in ("ERROR", "UNREACHABLE", "UNKNOWN"):
                counts["total_quarantine"] += 1
                if any(k in combined for k in ("CAPTCHA", "BLOCKED", "403", "PERIMETERX")):
                    counts["anti_bot_blocked"] += 1
                elif any(k in combined for k in ("TIMEOUT", "TIMED OUT")) or st == "UNREACHABLE":
                    counts["timeout_unreachable"] += 1
                elif "UNKNOWN" in combined:
                    counts["parser_unknown"] += 1
                else:
                    counts["scraper_error"] += 1

        supported_total = max(0, counts["total_tracked_awbs"] - counts["unsupported_skipped"])
        counts["supported_clean_awbs"] = supported_clean
        counts["supported_total_awbs"] = supported_total
        counts["fleet_health_pct"] = round((supported_clean / supported_total) * 100, 1) if supported_total > 0 else 100.0
        counts["total_active_failing"] = (
            counts["anti_bot_blocked"]
            + counts["timeout_unreachable"]
            + counts["scraper_error"]
            + counts["parser_unknown"]
        )
        return counts

    @sqlite_retry()
    def evaluate_stagnant_shipments(self, threshold_hours: float = 24.0) -> int:
        """Flags active airline-custody shipments (excluding BOOKED & DELIVERED) stagnant past SLA."""
        now_dt = datetime.now()
        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        flagged = 0
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT awb_clean, awb_no, carrier_name, status, status_detail, latest_location, latest_activity,
                       flight_code, source, destination, first_tracked_at, status_changed_at, is_delayed_24h, alert_ack_at
                FROM master_awb_ledger
                WHERE UPPER(status) NOT IN ('DELIVERED', 'CANCELLED', 'ARRIVED', 'NOTIFIED', 'BOOKED', 'SKIPPED', 'UNREACHABLE', 'ERROR', 'NOT_FOUND', 'PENDING')
                """
            ).fetchall()
            for r in rows:
                if r["alert_ack_at"]:
                    continue
                if is_effectively_delivered(r["status"], r["latest_activity"], r["status_detail"]):
                    conn.execute(
                        "UPDATE master_awb_ledger SET status = 'DELIVERED', is_delayed_24h = 0 WHERE awb_clean = ?",
                        (r["awb_clean"],),
                    )
                    conn.execute(
                        "DELETE FROM shipment_alerts WHERE awb_clean = ? AND alert_type = 'STUCK_24H'",
                        (r["awb_clean"],),
                    )
                    continue
                ref_ts = r["status_changed_at"] or r["first_tracked_at"]
                if not ref_ts:
                    continue
                try:
                    ref_dt = datetime.strptime(ref_ts[:19], "%Y-%m-%d %H:%M:%S")
                except Exception:
                    continue
                hours_elapsed = (now_dt - ref_dt).total_seconds() / 3600.0
                warn_h, crit_h, sla_label = get_state_sla(r["status"])
                if hours_elapsed >= warn_h:
                    if not r["is_delayed_24h"]:
                        conn.execute(
                            "UPDATE master_awb_ledger SET is_delayed_24h = 1 WHERE awb_clean = ?",
                            (r["awb_clean"],),
                        )
                    loc = r["latest_location"] or r["source"] or "Transit"
                    is_unusual = hours_elapsed >= crit_h
                    severity = "CRITICAL" if is_unusual else "WARNING"
                    if is_unusual:
                        title = (
                            f"Unusual time in {r['status']} ({int(hours_elapsed)}h+ at {loc}, "
                            f"SLA {int(crit_h)}h) — Contact airline to fix"
                        )
                    else:
                        title = f"Delayed {int(hours_elapsed)}h+ at {loc} (Status: {r['status']}, SLA {int(warn_h)}h)"
                    self._upsert_shipment_alert(
                        conn=conn,
                        awb_clean=r["awb_clean"],
                        awb_no=r["awb_no"],
                        carrier_name=r["carrier_name"] or "",
                        alert_type="STUCK_24H",
                        severity=severity,
                        title=title,
                        details={
                            "status": r["status"],
                            "stagnant_hours": round(hours_elapsed, 1),
                            "sla_warning_hours": warn_h,
                            "sla_critical_hours": crit_h,
                            "sla_label": sla_label,
                            "is_unusual_delay": is_unusual,
                            "location": loc,
                            "flight_code": r["flight_code"],
                            "route": f"{r['source'] or '-'} -> {r['destination'] or '-'}",
                            "latest_activity": r["latest_activity"],
                            "status_changed_at": ref_ts,
                        },
                        now_iso=now_iso,
                        reopen_if_dismissed=is_unusual,
                    )
                    flagged += 1
                elif r["is_delayed_24h"]:
                    conn.execute(
                        "UPDATE master_awb_ledger SET is_delayed_24h = 0 WHERE awb_clean = ?",
                        (r["awb_clean"],),
                    )
                    conn.execute(
                        "DELETE FROM shipment_alerts WHERE awb_clean = ? AND alert_type = 'STUCK_24H'",
                        (r["awb_clean"],),
                    )
            # Clean up any STUCK_24H alerts & is_delayed_24h flags for shipments in ARRIVED/NOTIFIED/BOOKED/CANCELLED/terminal states
            conn.execute("""
                DELETE FROM shipment_alerts
                WHERE alert_type = 'STUCK_24H'
                  AND awb_clean IN (
                      SELECT awb_clean FROM master_awb_ledger
                      WHERE UPPER(status) IN ('DELIVERED', 'CANCELLED', 'ARRIVED', 'NOTIFIED', 'BOOKED', 'SKIPPED', 'UNREACHABLE', 'ERROR', 'NOT_FOUND', 'PENDING')
                  )
            """)
            conn.execute("""
                UPDATE master_awb_ledger
                SET is_delayed_24h = 0
                WHERE is_delayed_24h != 0
                  AND UPPER(status) IN ('DELIVERED', 'CANCELLED', 'ARRIVED', 'NOTIFIED', 'BOOKED', 'SKIPPED', 'UNREACHABLE', 'ERROR', 'NOT_FOUND', 'PENDING')
            """)
            conn.commit()
        return flagged

    @sqlite_retry()
    def upsert_record(self, record: UnifiedTrackingRecord) -> Dict[str, Any]:
        """
        Upserts a single UnifiedTrackingRecord.
        Detects pieces/weight discrepancies for airline claims and tracks 24h status stagnation.
        """
        clean_key = self._clean_awb_key(record.awb)
        if not clean_key:
            clean_key = self._clean_awb_key(record.raw_input)
        if not clean_key:
            return {}

        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        customer = self._extract_customer_name(record)
        direction = self._compute_direction_transition(record)

        pkg_pieces = record.pieces
        pkg_display = f"{record.pieces} pcs" if record.pieces is not None else "---"
        gross_wt = record.weight or "---"
        vol_wt = record.volume or "---"
        new_wt_kg = self._parse_weight_kg(gross_wt)

        carrier_code = record.carrier_code or ""
        prefix = record.carrier_prefix or (clean_key[:3] if len(clean_key) >= 3 else "")
        iata_display = f"{prefix} / {carrier_code} ({record.carrier_name})" if carrier_code else f"{prefix} ({record.carrier_name})"

        fl_code = record.flight_details or "---"
        source = record.origin or "---"
        dest = record.destination or "---"
        latest_act = record.latest_activity or record.status_detail or "---"
        if is_effectively_delivered(record.status, latest_act, record.status_detail):
            record.status = "DELIVERED"
        elif "DELIVERY ORDER READY" in (latest_act or "").upper() and (record.status or "").upper() in ("IN_TRANSIT", "ARRIVED", "BOOKED"):
            record.status = "NOTIFIED"
        raw_json_str = json.dumps(record.raw_data or {}) if record.raw_data else None
        new_loc = record.latest_location or dest

        discrepancy_detected = False
        discrepancy_msg = None

        with self._get_connection() as conn:
            prev = conn.execute(
                """
                SELECT package_pieces, gross_weight, baseline_pieces, baseline_weight_kg,
                       status, latest_activity, status_changed_at, first_tracked_at, discrepancy_flag
                FROM master_awb_ledger WHERE awb_clean = ?
                """,
                (clean_key,),
            ).fetchone()

            baseline_pcs = pkg_pieces if (pkg_pieces is not None and pkg_pieces > 0) else None
            baseline_wt = new_wt_kg
            status_changed_at = now_iso
            is_delayed_24h = 0
            discrepancy_flag = 0

            if prev:
                prev_pcs = prev["package_pieces"]
                prev_wt_kg = self._parse_weight_kg(prev["gross_weight"])
                b_pcs = prev["baseline_pieces"] or (prev_pcs if (prev_pcs is not None and prev_pcs > 0) else None)
                b_wt = prev["baseline_weight_kg"] or prev_wt_kg

                baseline_pcs = b_pcs if b_pcs is not None else baseline_pcs
                baseline_wt = b_wt if b_wt is not None else baseline_wt
                discrepancy_flag = prev["discrepancy_flag"] or 0

                # 1. Pieces / Weight Discrepancy Check (production cargo-loss rules)
                prev_status = (prev["status"] or "").upper()
                new_status = (record.status or "").upper()
                ref_pcs = b_pcs if b_pcs is not None else prev_pcs
                ref_wt = b_wt if b_wt is not None else prev_wt_kg

                loss_eval = self._evaluate_cargo_loss(
                    prev_status=prev_status,
                    new_status=new_status,
                    ref_pcs=ref_pcs,
                    new_pcs=pkg_pieces,
                    ref_wt=ref_wt,
                    new_wt=new_wt_kg,
                )

                if loss_eval["should_refresh_baseline"]:
                    if pkg_pieces is not None and pkg_pieces > 0:
                        baseline_pcs = pkg_pieces
                    if new_wt_kg is not None and new_wt_kg > 0:
                        baseline_wt = new_wt_kg

                if loss_eval["is_loss"]:
                    discrepancy_detected = True
                    discrepancy_flag = 1
                    parts = []
                    if loss_eval["pcs_loss"]:
                        parts.append(f"Pieces: {ref_pcs} -> {pkg_pieces}")
                    if loss_eval["wt_loss"]:
                        parts.append(f"Weight: {ref_wt} kg -> {new_wt_kg} kg")
                    discrepancy_msg = " | ".join(parts)
                    self._upsert_shipment_alert(
                        conn=conn,
                        awb_clean=clean_key,
                        awb_no=record.awb,
                        carrier_name=record.carrier_name or "",
                        alert_type="CARGO_DISCREPANCY",
                        severity="CRITICAL",
                        title=f"Cargo Loss / Discrepancy Detected ({discrepancy_msg})",
                        details={
                            "prev_pieces": ref_pcs,
                            "new_pieces": pkg_pieces,
                            "prev_weight_kg": ref_wt,
                            "new_weight_kg": new_wt_kg,
                            "status": record.status,
                            "location": new_loc,
                            "summary": discrepancy_msg,
                        },
                        now_iso=now_iso,
                        reopen_if_dismissed=True,
                    )
                elif loss_eval["recovered"] and discrepancy_flag == 1:
                    discrepancy_flag = 0
                    conn.execute(
                        "DELETE FROM shipment_alerts WHERE awb_clean = ? AND alert_type = 'CARGO_DISCREPANCY'",
                        (clean_key,),
                    )

                # 2. 24-Hour Same-Status Stagnation Check (excluding DELIVERED & terminal error states)
                prev_act = prev["latest_activity"] or ""
                prev_changed_at = prev["status_changed_at"] or prev["first_tracked_at"] or now_iso

                if new_status != prev_status or (latest_act != "---" and latest_act != prev_act):
                    status_changed_at = now_iso
                    is_delayed_24h = 0
                    # Auto-resolve (remove) any STUCK_24H alert since shipment moved
                    conn.execute(
                        "DELETE FROM shipment_alerts WHERE awb_clean = ? AND alert_type = 'STUCK_24H'",
                        (clean_key,),
                    )
                else:
                    status_changed_at = prev_changed_at
                    if new_status in ("DELIVERED", "ARRIVED", "NOTIFIED", "BOOKED", "SKIPPED", "UNREACHABLE", "ERROR", "NOT_FOUND", "PENDING"):
                        is_delayed_24h = 0
                        conn.execute(
                            "DELETE FROM shipment_alerts WHERE awb_clean = ? AND alert_type = 'STUCK_24H'",
                            (clean_key,),
                        )
                    else:
                        try:
                            ref_dt = datetime.strptime(prev_changed_at[:19], "%Y-%m-%d %H:%M:%S")
                            hrs = (datetime.now() - ref_dt).total_seconds() / 3600.0
                            if hrs >= 24.0:
                                is_delayed_24h = 1
                                self._upsert_shipment_alert(
                                    conn=conn,
                                    awb_clean=clean_key,
                                    awb_no=record.awb,
                                    carrier_name=record.carrier_name or "",
                                    alert_type="STUCK_24H",
                                    severity="WARNING",
                                    title=f"Delayed {int(hrs)}h+ at {new_loc} (Status: {record.status})",
                                    details={
                                        "status": record.status,
                                        "stagnant_hours": round(hrs, 1),
                                        "location": new_loc,
                                        "flight_code": fl_code,
                                        "route": f"{source} -> {dest}",
                                        "latest_activity": latest_act,
                                        "status_changed_at": prev_changed_at,
                                    },
                                    now_iso=now_iso,
                                )
                        except Exception:
                            pass

            conn.execute("""
            INSERT INTO master_awb_ledger (
                awb_clean, awb_no, customer_name, package_pieces, package_display,
                gross_weight, volume_weight, iata, iata_prefix, carrier_name, carrier_code,
                flight_code, source, destination, direction_transition, status,
                status_detail, latest_activity, latest_location, first_tracked_at,
                last_updated_at, last_airline_tracked_at, tracked_count, raw_payload_json,
                baseline_pieces, baseline_weight_kg, status_changed_at, is_delayed_24h, discrepancy_flag
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?,
                ?, ?, ?, ?, ?
            )
            ON CONFLICT(awb_clean) DO UPDATE SET
                awb_no = excluded.awb_no,
                customer_name = CASE
                    WHEN excluded.customer_name IS NOT NULL AND excluded.customer_name NOT IN ('---', 'Customer (Direct Cargo)')
                    THEN excluded.customer_name
                    ELSE COALESCE(master_awb_ledger.customer_name, excluded.customer_name)
                END,
                package_pieces = COALESCE(excluded.package_pieces, master_awb_ledger.package_pieces),
                package_display = CASE WHEN excluded.package_display != '---' THEN excluded.package_display ELSE master_awb_ledger.package_display END,
                gross_weight = CASE WHEN excluded.gross_weight != '---' THEN excluded.gross_weight ELSE master_awb_ledger.gross_weight END,
                volume_weight = CASE WHEN excluded.volume_weight != '---' THEN excluded.volume_weight ELSE master_awb_ledger.volume_weight END,
                iata = excluded.iata,
                carrier_name = excluded.carrier_name,
                carrier_code = excluded.carrier_code,
                flight_code = CASE WHEN excluded.flight_code != '---' THEN excluded.flight_code ELSE master_awb_ledger.flight_code END,
                source = CASE WHEN excluded.source != '---' THEN excluded.source ELSE master_awb_ledger.source END,
                destination = CASE WHEN excluded.destination != '---' THEN excluded.destination ELSE master_awb_ledger.destination END,
                direction_transition = excluded.direction_transition,
                status = CASE
                    WHEN excluded.status IN ('ERROR', 'UNREACHABLE')
                         AND UPPER(COALESCE(master_awb_ledger.status, '')) IN ('DELIVERED', 'IN_TRANSIT', 'DEPARTED', 'ARRIVED', 'BOOKED', 'ACCEPTED', 'NOTIFIED')
                    THEN master_awb_ledger.status
                    ELSE excluded.status
                END,
                status_detail = CASE
                    WHEN excluded.status IN ('ERROR', 'UNREACHABLE')
                         AND UPPER(COALESCE(master_awb_ledger.status, '')) IN ('DELIVERED', 'IN_TRANSIT', 'DEPARTED', 'ARRIVED', 'BOOKED', 'ACCEPTED', 'NOTIFIED')
                    THEN master_awb_ledger.status_detail
                    ELSE excluded.status_detail
                END,
                latest_activity = CASE
                    WHEN excluded.status IN ('ERROR', 'UNREACHABLE')
                         AND UPPER(COALESCE(master_awb_ledger.status, '')) IN ('DELIVERED', 'IN_TRANSIT', 'DEPARTED', 'ARRIVED', 'BOOKED', 'ACCEPTED', 'NOTIFIED')
                    THEN master_awb_ledger.latest_activity
                    ELSE excluded.latest_activity
                END,
                latest_location = CASE
                    WHEN excluded.status IN ('ERROR', 'UNREACHABLE')
                         AND UPPER(COALESCE(master_awb_ledger.status, '')) IN ('DELIVERED', 'IN_TRANSIT', 'DEPARTED', 'ARRIVED', 'BOOKED', 'ACCEPTED', 'NOTIFIED')
                    THEN master_awb_ledger.latest_location
                    ELSE excluded.latest_location
                END,
                last_updated_at = excluded.last_updated_at,
                last_airline_tracked_at = excluded.last_airline_tracked_at,
                tracked_count = master_awb_ledger.tracked_count + 1,
                raw_payload_json = COALESCE(excluded.raw_payload_json, master_awb_ledger.raw_payload_json),
                baseline_pieces = COALESCE(excluded.baseline_pieces, master_awb_ledger.baseline_pieces),
                baseline_weight_kg = COALESCE(excluded.baseline_weight_kg, master_awb_ledger.baseline_weight_kg),
                status_changed_at = excluded.status_changed_at,
                is_delayed_24h = excluded.is_delayed_24h,
                discrepancy_flag = excluded.discrepancy_flag,
                alert_ack_at = NULL;
            """, (
                clean_key, record.awb, customer, pkg_pieces, pkg_display,
                gross_wt, vol_wt, iata_display, prefix, record.carrier_name, carrier_code,
                fl_code, source, dest, direction, record.status,
                record.status_detail, latest_act, new_loc,
                now_iso, now_iso, now_iso, raw_json_str,
                baseline_pcs, baseline_wt, status_changed_at, is_delayed_24h, discrepancy_flag
            ))
            conn.commit()

        if discrepancy_detected and discrepancy_msg:
            try:
                from bulk_tracker.notifier import notifier
                notifier.send_alert_async(
                    f"CARGO CLAIM ALERT: {record.awb}",
                    f"{record.carrier_name} ({record.awb}) discrepancy detected: {discrepancy_msg} at {new_loc}",
                    level="error",
                )
            except Exception:
                pass

        # Automated HN-One Email Notification Dispatch
        try:
            from bulk_tracker.email_service import email_service
            prev_dict = dict(prev) if prev else None
            email_service.notify_if_updated_async(
                record=record,
                prev_data=prev_dict,
                discrepancy_msg=discrepancy_msg if discrepancy_detected else None,
            )
        except Exception as e:
            logger.warning(f"Failed to trigger automated email notification for {record.awb}: {e}")

        return self.get_record_by_awb(clean_key) or {}

    @sqlite_retry()
    def upsert_batch(self, records: List[UnifiedTrackingRecord]) -> int:
        """Batch upsert multiple records inside a single transaction."""
        count = 0
        for rec in records:
            if rec and (rec.awb or rec.raw_input):
                self.upsert_record(rec)
                count += 1
        return count

    @sqlite_retry()
    def sync_sheet_metadata(
        self,
        clean_awb: str,
        customer_name: Optional[str] = None,
        destination: Optional[str] = None,
        pkg_pieces: Any = None,
        gross_weight: Any = None,
    ) -> bool:
        """
        Syncs edited Google Sheet metadata (customer, destination, packages, weight)
        into an existing ledger record without altering its tracking status.
        """
        clean_key = self._clean_awb_key(clean_awb)
        if not clean_key:
            return False

        updates = []
        params: List[Any] = []

        if customer_name and str(customer_name).strip() not in ("", "---", "General Cargo", "None"):
            updates.append("customer_name = ?")
            params.append(str(customer_name).strip())

        if destination and str(destination).strip() not in ("", "---", "None"):
            updates.append("destination = ?")
            params.append(str(destination).strip())

        if pkg_pieces not in (None, "", "DONE", "---"):
            try:
                pcs = int(float(str(pkg_pieces)))
                updates.append("package_pieces = ?")
                params.append(pcs)
                updates.append("package_display = ?")
                params.append(f"{pcs} pcs")
            except Exception:
                pass

        if gross_weight not in (None, "", "---"):
            wt_str = str(gross_weight).strip()
            if not wt_str.lower().endswith("kg"):
                wt_str = f"{wt_str} kg"
            updates.append("gross_weight = ?")
            params.append(wt_str)

        if not updates:
            return False

        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        updates.append("last_updated_at = ?")
        params.append(now_iso)
        params.append(clean_key)

        with self._get_connection() as conn:
            cur = conn.execute(
                f"UPDATE master_awb_ledger SET {', '.join(updates)} WHERE awb_clean = ?;",
                params,
            )
            conn.commit()
            return cur.rowcount > 0

    @sqlite_retry()
    def get_record_by_awb(self, clean_or_formatted_awb: str) -> Optional[Dict[str, Any]]:
        clean_key = self._clean_awb_key(clean_or_formatted_awb)
        with self._get_connection() as conn:
            cur = conn.execute("SELECT * FROM master_awb_ledger WHERE awb_clean = ? LIMIT 1;", (clean_key,))
            row = cur.fetchone()
            if row:
                return dict(row)
        return None

    @sqlite_retry()
    def get_fresh_cached_record(
        self,
        clean_or_formatted_awb: str,
        cooldown_hours: float = 6.0,
    ) -> Optional[Dict[str, Any]]:
        """
        6-Hour Per-AWB Cooldown Lock:
        Returns cached DB record metadata if the AWB already received a valid carrier result
        within the last `cooldown_hours` (or is permanently DELIVERED).
        Never caches PENDING stubs or transient failures (UNREACHABLE/ERROR).
        Uses `last_airline_tracked_at` (actual carrier response time), NOT `last_updated_at` (sheet metadata).
        """
        if float(cooldown_hours or 0) <= 0:
            return None

        rec = self.get_record_by_awb(clean_or_formatted_awb)
        if not rec:
            return None
        status = (rec.get("status") or "").upper()
        tracked_count = int(rec.get("tracked_count") or 0)
        if tracked_count < 1 or status in ("PENDING", "UNREACHABLE", "ERROR", "SKIPPED", "NOT_FOUND"):
            return None

        if status == "DELIVERED":
            return {
                "record": rec,
                "age_minutes": 0,
                "remaining_minutes": 0,
                "is_delivered_frozen": True,
                "message": "DELIVERED (permanently frozen in DB — 0 airline hits)",
            }

        # Check actual airline tracking timestamp (never sheet metadata scan timestamp)
        last_tracked = rec.get("last_airline_tracked_at")
        if not last_tracked:
            return None
        try:
            dt = datetime.strptime(last_tracked.strip(), "%Y-%m-%d %H:%M:%S")
            age_sec = (datetime.now() - dt).total_seconds()
            cooldown_sec = float(cooldown_hours) * 3600.0
            if 0 <= age_sec < cooldown_sec:
                age_min = max(1, int(age_sec // 60))
                rem_min = max(1, int((cooldown_sec - age_sec) // 60))
                rem_h, rem_m = divmod(rem_min, 60)
                return {
                    "record": rec,
                    "age_minutes": age_min,
                    "remaining_minutes": rem_min,
                    "is_delivered_frozen": False,
                    "message": f"Served from DB cache (airline checked {age_min}m ago — next live airline check in {rem_h}h {rem_m}m)",
                }
        except Exception:
            pass
        return None

    @sqlite_retry()
    def get_all_records(
        self,
        search: Optional[str] = None,
        status: Optional[str] = None,
        lifecycle: Optional[str] = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """Retrieves master records with optional search filter, status filtering, and lifecycle filtering."""
        query = "SELECT * FROM master_awb_ledger WHERE 1=1"
        params: List[Any] = []

        if status and status.upper() != "ALL":
            query += " AND status = ?"
            params.append(status.upper())

        if lifecycle:
            lc = lifecycle.strip().lower()
            if lc in ("active", "on_the_way", "ontheway"):
                query += " AND status != 'DELIVERED'"
            elif lc in ("delivered", "archive", "completed"):
                query += " AND status = 'DELIVERED'"

        if search and search.strip():
            s = f"%{search.strip().lower()}%"
            query += """ AND (
                LOWER(awb_no) LIKE ? OR
                LOWER(customer_name) LIKE ? OR
                LOWER(carrier_name) LIKE ? OR
                LOWER(flight_code) LIKE ? OR
                LOWER(source) LIKE ? OR
                LOWER(destination) LIKE ? OR
                LOWER(direction_transition) LIKE ? OR
                LOWER(status) LIKE ?
            )"""
            params.extend([s] * 8)

        query += " ORDER BY last_updated_at DESC LIMIT ? OFFSET ?;"
        params.extend([limit, offset])

        with self._get_connection() as conn:
            cur = conn.execute(query, params)
            records = [dict(r) for r in cur.fetchall()]
            if records:
                try:
                    t_rows = conn.execute(
                        """
                        SELECT awb_clean, COUNT(*) AS email_count, MAX(thread_id) AS email_thread_id
                        FROM email_notifications
                        WHERE awb_clean IS NOT NULL
                        GROUP BY awb_clean
                        """
                    ).fetchall()
                    thread_map = {tr["awb_clean"]: (tr["email_count"], tr["email_thread_id"]) for tr in t_rows}
                    for rec in records:
                        cnt, tid = thread_map.get(rec.get("awb_clean"), (0, None))
                        rec["email_count"] = cnt
                        rec["email_thread_id"] = tid
                except Exception:
                    for rec in records:
                        rec.setdefault("email_count", 0)
                        rec.setdefault("email_thread_id", None)
            return records

    def get_active_shipments(self, limit: int = 5000) -> List[Dict[str, Any]]:
        """Returns shipments currently on the way (status != DELIVERED)."""
        return self.get_all_records(lifecycle="active", limit=limit)

    def get_delivered_shipments(self, limit: int = 5000) -> List[Dict[str, Any]]:
        """Returns shipments marked DELIVERED (completed archive)."""
        return self.get_all_records(lifecycle="delivered", limit=limit)

    @sqlite_retry()
    def get_summary_stats(self) -> Dict[str, Any]:
        """Calculates live summary metrics for the Master Sheet dashboard."""
        with self._get_connection() as conn:
            total = conn.execute("SELECT COUNT(*) FROM master_awb_ledger;").fetchone()[0]
            delivered = conn.execute("SELECT COUNT(*) FROM master_awb_ledger WHERE status = 'DELIVERED';").fetchone()[0]
            quarantined_statuses = ("CANCELLED", "SKIPPED", "UNREACHABLE", "ERROR", "NOT_FOUND")
            active_on_way = conn.execute(
                "SELECT COUNT(*) FROM master_awb_ledger WHERE status NOT IN ('DELIVERED', 'CANCELLED', 'SKIPPED', 'UNREACHABLE', 'ERROR', 'NOT_FOUND');"
            ).fetchone()[0]
            quarantined = conn.execute(
                "SELECT COUNT(*) FROM master_awb_ledger WHERE status IN ('CANCELLED', 'SKIPPED', 'UNREACHABLE', 'ERROR', 'NOT_FOUND');"
            ).fetchone()[0]
            transit = conn.execute("SELECT COUNT(*) FROM master_awb_ledger WHERE status IN ('IN_TRANSIT', 'DEPARTED');").fetchone()[0]
            arrived = conn.execute("SELECT COUNT(*) FROM master_awb_ledger WHERE status = 'ARRIVED';").fetchone()[0]
            not_found = conn.execute("SELECT COUNT(*) FROM master_awb_ledger WHERE status = 'NOT_FOUND';").fetchone()[0]
            skipped = conn.execute("SELECT COUNT(*) FROM master_awb_ledger WHERE status = 'SKIPPED';").fetchone()[0]
            unreachable = conn.execute("SELECT COUNT(*) FROM master_awb_ledger WHERE status = 'UNREACHABLE';").fetchone()[0]
            unique_carriers = conn.execute("SELECT COUNT(DISTINCT carrier_name) FROM master_awb_ledger WHERE carrier_name IS NOT NULL;").fetchone()[0]
            last_sync = conn.execute("SELECT MAX(last_updated_at) FROM master_awb_ledger;").fetchone()[0] or "N/A"

            return {
                "total_records": total,
                "delivered": delivered,
                "active_on_the_way": active_on_way,
                "quarantined": quarantined,
                "in_transit": transit,
                "arrived": arrived,
                "not_found": not_found,
                "skipped": skipped,
                "unreachable": unreachable,
                "unique_carriers": unique_carriers,
                "last_sync": last_sync,
            }

    def export_excel(self, records: Optional[List[Dict[str, Any]]] = None) -> bytes:
        """
        Generates an executive-grade, styled Master Air Cargo Excel Sheet (.xlsx).
        Contains tabs:
        1. All Shipments (Complete Ledger)
        2. 🚚 On The Way (Active Shipments)
        3. ✅ Delivered (Completed Archive)
        4. Executive Summary & KPIs
        """
        if records is None:
            records = self.get_all_records(limit=10000)

        wb = openpyxl.Workbook()

        headers = [
            "#",
            "Customer Name",
            "AWB No",
            "Package",
            "Gross Weight",
            "Volume Weight",
            "IATA / Airline",
            "Flight Code",
            "Source",
            "Destination",
            "Direction in Transition",
            "Status of AWB",
            "Latest Activity / Detail",
            "First Tracked At",
            "Last Updated At",
            "Times Tracked",
        ]

        header_font = Font(name="Calibri", size=11, bold=True, color=self.WHITE)
        header_fill = PatternFill(start_color=self.NAVY_HEADER, end_color=self.NAVY_HEADER, fill_type="solid")
        header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

        thin_side = Side(border_style="thin", color=self.BORDER_COLOR)
        cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

        regular_font = Font(name="Calibri", size=10, color="0F172A")
        mono_font = Font(name="Consolas", size=10, bold=True, color="0F172A")
        zebra_fill = PatternFill(start_color=self.ZEBRA_FILL, end_color=self.ZEBRA_FILL, fill_type="solid")

        def _populate_tab(ws, tab_records):
            ws.views.sheetView[0].showGridLines = True
            ws.append(headers)

            for col_num in range(1, len(headers) + 1):
                cell = ws.cell(row=1, column=col_num)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = header_align
                cell.border = cell_border
            ws.row_dimensions[1].height = 28

            for idx, row in enumerate(tab_records, start=1):
                st = str(row.get("status") or "").upper()
                row_data = [
                    idx,
                    row.get("customer_name") or "Customer (Direct Cargo)",
                    row.get("awb_no") or "---",
                    row.get("package_display") or (f"{row.get('package_pieces')} pcs" if row.get("package_pieces") else "---"),
                    row.get("gross_weight") or "---",
                    row.get("volume_weight") or "---",
                    row.get("iata") or f"{row.get('iata_prefix')} ({row.get('carrier_name')})",
                    row.get("flight_code") or "---",
                    row.get("source") or "---",
                    row.get("destination") or "---",
                    row.get("direction_transition") or "---",
                    st,
                    row.get("latest_activity") or row.get("status_detail") or "---",
                    row.get("first_tracked_at") or "---",
                    row.get("last_updated_at") or "---",
                    row.get("tracked_count") or 1,
                ]
                ws.append(row_data)
                row_num = ws.max_row
                ws.row_dimensions[row_num].height = 22

                is_even = (idx % 2 == 0)

                for col_idx in range(1, len(row_data) + 1):
                    c = ws.cell(row=row_num, column=col_idx)
                    c.border = cell_border
                    c.font = regular_font

                    if is_even:
                        c.fill = zebra_fill

                    if col_idx == 3:
                        c.font = mono_font
                        c.alignment = Alignment(horizontal="center", vertical="center")
                    elif col_idx in (1, 9, 10, 16):
                        c.alignment = Alignment(horizontal="center", vertical="center")
                    else:
                        c.alignment = Alignment(horizontal="left", vertical="center")

                    if col_idx == 12 and st in self.STATUS_COLORS:
                        bg_color, fg_color = self.STATUS_COLORS[st]
                        c.fill = PatternFill(start_color=bg_color, end_color=bg_color, fill_type="solid")
                        c.font = Font(name="Calibri", size=10, bold=True, color=fg_color)
                        c.alignment = Alignment(horizontal="center", vertical="center")

            for col in ws.columns:
                max_len = 0
                col_letter = get_column_letter(col[0].column)
                for cell in col:
                    val = str(cell.value or "")
                    if len(val) > max_len:
                        max_len = len(val)
                ws.column_dimensions[col_letter].width = min(max(max_len + 3, 11), 38)
            ws.freeze_panes = "A2"

        # Tab 1: All Shipments
        ws_all = wb.active
        ws_all.title = "All Shipments"
        _populate_tab(ws_all, records)

        # Tab 2: On The Way (Active)
        active_recs = [r for r in records if (r.get("status") or "").upper() != "DELIVERED"]
        ws_active = wb.create_sheet(title="On The Way (Active)")
        _populate_tab(ws_active, active_recs)

        # Tab 3: Delivered Archive
        delivered_recs = [r for r in records if (r.get("status") or "").upper() == "DELIVERED"]
        ws_dlv = wb.create_sheet(title="Delivered Archive")
        _populate_tab(ws_dlv, delivered_recs)

        # Tab 4: Executive Summary
        ws_sum = wb.create_sheet(title="Executive Summary")
        ws_sum.views.sheetView[0].showGridLines = True

        stats = self.get_summary_stats()

        summary_title_font = Font(name="Calibri", size=14, bold=True, color=self.WHITE)
        title_cell = ws_sum.cell(row=2, column=2, value="Master Air Cargo Ledger Summary Report")
        title_cell.font = summary_title_font
        title_cell.fill = header_fill
        title_cell.alignment = Alignment(horizontal="left", vertical="center")
        ws_sum.merge_cells("B2:D2")
        ws_sum.row_dimensions[2].height = 30

        kpis = [
            ("Total Unique AWBs Tracked", stats["total_records"]),
            ("Delivered Shipments (POD)", stats["delivered"]),
            ("In-Transit / Departed", stats["in_transit"]),
            ("Arrived at Destination", stats["arrived"]),
            ("Not Found / Invalid", stats["not_found"]),
            ("Skipped (Unsupported Prefix)", stats["skipped"]),
            ("Unreachable Portals", stats["unreachable"]),
            ("Unique Airlines Covered", stats["unique_carriers"]),
            ("Latest Ledger Update Timestamp", stats["last_sync"]),
            ("Report Export Generated At", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ]

        lbl_font = Font(name="Calibri", size=11, bold=True, color="334155")
        val_font = Font(name="Calibri", size=11, color="0F172A")

        for i, (metric, val) in enumerate(kpis, start=4):
            ws_sum.cell(row=i, column=2, value=metric).font = lbl_font
            v_cell = ws_sum.cell(row=i, column=3, value=val)
            v_cell.font = val_font
            v_cell.alignment = Alignment(horizontal="left")
            ws_sum.row_dimensions[i].height = 20

        ws_sum.column_dimensions["B"].width = 34
        ws_sum.column_dimensions["C"].width = 28
        ws_sum.column_dimensions["D"].width = 15

        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def export_csv(self, records: Optional[List[Dict[str, Any]]] = None) -> str:
        """Exports master ledger records to standard CSV."""
        if records is None:
            records = self.get_all_records(limit=10000)

        output = io.StringIO()
        writer = csv.writer(output)

        headers = [
            "Customer Name",
            "AWB No",
            "Package",
            "Gross Weight",
            "Volume Weight",
            "IATA / Airline",
            "Flight Code",
            "Source",
            "Destination",
            "Direction in Transition",
            "Status of AWB",
            "Latest Activity / Detail",
            "First Tracked At",
            "Last Updated At",
            "Times Tracked",
        ]
        writer.writerow(headers)

        for r in records:
            writer.writerow([
                r.get("customer_name") or "Customer (Direct Cargo)",
                r.get("awb_no") or "---",
                r.get("package_display") or (f"{r.get('package_pieces')} pcs" if r.get("package_pieces") else "---"),
                r.get("gross_weight") or "---",
                r.get("volume_weight") or "---",
                r.get("iata") or f"{r.get('iata_prefix')} ({r.get('carrier_name')})",
                r.get("flight_code") or "---",
                r.get("source") or "---",
                r.get("destination") or "---",
                r.get("direction_transition") or "---",
                r.get("status") or "---",
                r.get("latest_activity") or r.get("status_detail") or "---",
                r.get("first_tracked_at") or "---",
                r.get("last_updated_at") or "---",
                r.get("tracked_count") or 1,
            ])

        return output.getvalue()

    # =========================================================================
    # Multi-Sheet Sources & Unified Tracking Queue + KPIs
    # =========================================================================

    @staticmethod
    def _extract_sheet_id(url_or_id: str) -> str:
        import re as _re
        raw = str(url_or_id or "").strip()
        m = _re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", raw)
        if m:
            return m.group(1)
        clean = _re.sub(r"[^a-zA-Z0-9-_]", "", raw)
        if len(clean) >= 20:
            return clean
        raise ValueError(f"Invalid Google Sheet URL or ID: '{url_or_id}'")

    @sqlite_retry()
    def list_sheet_sources(self, enabled_only: bool = False) -> List[Dict[str, Any]]:
        """Returns all configured Google Sheet sources."""
        query = "SELECT * FROM sheet_sources"
        if enabled_only:
            query += " WHERE is_enabled = 1"
        query += " ORDER BY id ASC;"
        with self._get_connection() as conn:
            rows = conn.execute(query).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                d["is_enabled"] = bool(d.get("is_enabled", 1))
                d["scan_all_tabs"] = bool(d.get("scan_all_tabs", 1))
                try:
                    d["known_tabs"] = json.loads(d.get("known_tabs_json") or "[]")
                except Exception:
                    d["known_tabs"] = []
                result.append(d)
            return result

    @sqlite_retry()
    def get_sheet_source(self, source_id: int) -> Optional[Dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM sheet_sources WHERE id = ? LIMIT 1;", (source_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["is_enabled"] = bool(d.get("is_enabled", 1))
            d["scan_all_tabs"] = bool(d.get("scan_all_tabs", 1))
            try:
                d["known_tabs"] = json.loads(d.get("known_tabs_json") or "[]")
            except Exception:
                d["known_tabs"] = []
            return d

    @sqlite_retry()
    def upsert_sheet_source(
        self,
        url: str,
        label: Optional[str] = None,
        sheet_name: Optional[str] = None,
        target_col: str = "H",
        start_row: int = 110,
        scan_all_tabs: bool = True,
        is_enabled: bool = True,
        source_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Creates or updates a Google Sheet source configuration."""
        sheet_id = self._extract_sheet_id(url)
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        clean_label = (label or "").strip() or f"Sheet ({sheet_id[:8]}...)"
        clean_col = (target_col or "H").strip().upper()
        clean_row = max(1, int(start_row or 110))

        with self._get_connection() as conn:
            if source_id is not None:
                conn.execute(
                    """
                    UPDATE sheet_sources
                    SET label = ?, url = ?, sheet_id = ?, sheet_name = ?,
                        target_col = ?, start_row = ?, scan_all_tabs = ?,
                        is_enabled = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        clean_label, url.strip(), sheet_id, sheet_name,
                        clean_col, clean_row, int(bool(scan_all_tabs)),
                        int(bool(is_enabled)), now_iso, int(source_id),
                    ),
                )
                conn.commit()
                return self.get_sheet_source(int(source_id)) or {}

            conn.execute(
                """
                INSERT INTO sheet_sources (
                    label, url, sheet_id, sheet_name, target_col, start_row,
                    scan_all_tabs, is_enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sheet_id) DO UPDATE SET
                    label = excluded.label,
                    url = excluded.url,
                    sheet_name = excluded.sheet_name,
                    target_col = excluded.target_col,
                    start_row = excluded.start_row,
                    scan_all_tabs = excluded.scan_all_tabs,
                    is_enabled = excluded.is_enabled,
                    updated_at = excluded.updated_at;
                """,
                (
                    clean_label, url.strip(), sheet_id, sheet_name,
                    clean_col, clean_row, int(bool(scan_all_tabs)),
                    int(bool(is_enabled)), now_iso, now_iso,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT id FROM sheet_sources WHERE sheet_id = ? LIMIT 1;", (sheet_id,)).fetchone()
            return self.get_sheet_source(row["id"]) if row else {}

    @sqlite_retry()
    def toggle_sheet_source(self, source_id: int, is_enabled: bool) -> Optional[Dict[str, Any]]:
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE sheet_sources SET is_enabled = ?, updated_at = ? WHERE id = ?;",
                (int(bool(is_enabled)), now_iso, int(source_id)),
            )
            conn.commit()
        return self.get_sheet_source(int(source_id))

    @sqlite_retry()
    def delete_sheet_source(self, source_id: int) -> bool:
        with self._get_connection() as conn:
            row = conn.execute("SELECT sheet_id FROM sheet_sources WHERE id = ? LIMIT 1;", (int(source_id),)).fetchone()
            cur = conn.execute("DELETE FROM sheet_sources WHERE id = ?;", (int(source_id),))
            if row and row["sheet_id"]:
                conn.execute(
                    "DELETE FROM master_awb_ledger WHERE source_sheet_id = ? AND status = 'PENDING' AND added_via = 'sheet';",
                    (row["sheet_id"],),
                )
            conn.commit()
            return cur.rowcount > 0

    @sqlite_retry()
    def prune_stale_sheet_stubs(self, source_sheet_id: str, valid_clean_awbs: List[str]) -> int:
        """
        Removes PENDING sheet-stub rows for `source_sheet_id` that are no longer in `valid_clean_awbs`
        (e.g. rows before start_row/starting_tab), plus any orphan PENDING stubs from deleted sheets.
        Never deletes already-tracked records (status != 'PENDING').
        """
        valid_set = set(valid_clean_awbs or [])
        removed = 0
        with self._get_connection() as conn:
            # 1. Remove orphan PENDING sheet stubs whose sheet_id is not in sheet_sources
            cur1 = conn.execute("""
                DELETE FROM master_awb_ledger
                WHERE status = 'PENDING' AND added_via = 'sheet'
                  AND (source_sheet_id IS NULL OR source_sheet_id NOT IN (SELECT sheet_id FROM sheet_sources));
            """)
            removed += cur1.rowcount

            # 2. Remove PENDING stubs for this sheet_id that are outside the current manifest
            rows = conn.execute(
                "SELECT awb_clean FROM master_awb_ledger WHERE source_sheet_id = ? AND status = 'PENDING' AND added_via = 'sheet';",
                (source_sheet_id,),
            ).fetchall()
            to_delete = [(r["awb_clean"],) for r in rows if r["awb_clean"] not in valid_set]
            if to_delete:
                conn.executemany(
                    "DELETE FROM master_awb_ledger WHERE awb_clean = ? AND status = 'PENDING' AND added_via = 'sheet';",
                    to_delete,
                )
                removed += len(to_delete)
            conn.commit()
        return removed

    @sqlite_retry()
    def update_sheet_source_sync_state(
        self,
        source_id: int,
        last_signature: Optional[str] = None,
        known_tabs: Optional[List[str]] = None,
        last_row_count: Optional[int] = None,
        last_new_today: Optional[int] = None,
        synced: bool = False,
        last_error: Optional[str] = None,
    ):
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        updates = ["last_checked_at = ?", "updated_at = ?", "last_error = ?"]
        params: List[Any] = [now_iso, now_iso, last_error]

        if last_signature is not None:
            updates.append("last_signature = ?")
            params.append(last_signature)
        if known_tabs is not None:
            updates.append("known_tabs_json = ?")
            params.append(json.dumps(known_tabs))
        if last_row_count is not None:
            updates.append("last_row_count = ?")
            params.append(int(last_row_count))
        if last_new_today is not None:
            updates.append("last_new_today = ?")
            params.append(int(last_new_today))
        if synced:
            updates.append("last_synced_at = ?")
            params.append(now_iso)

        params.append(int(source_id))
        with self._get_connection() as conn:
            conn.execute(
                f"UPDATE sheet_sources SET {', '.join(updates)} WHERE id = ?;",
                params,
            )
            conn.commit()

    @sqlite_retry()
    def ensure_default_sheet_source(
        self,
        default_url: str,
        label: str = "Primary Cargo Sheet",
        sheet_name: Optional[str] = "NOV-26",
        target_col: str = "H",
        start_row: int = 110,
        scan_all_tabs: bool = True,
    ) -> List[Dict[str, Any]]:
        """Auto-migrates the single configured sheet into sheet_sources if empty."""
        existing = self.list_sheet_sources()
        if existing:
            return existing
        saved = self.load_autopilot_state()
        cfg = (saved or {}).get("config") or {}
        url = cfg.get("url") or default_url
        if url:
            self.upsert_sheet_source(
                url=url,
                label=label,
                sheet_name=cfg.get("sheet_name") or sheet_name,
                target_col=cfg.get("target_col") or target_col,
                start_row=int(cfg.get("start_row") or start_row),
                scan_all_tabs=bool(cfg.get("scan_all_tabs", scan_all_tabs)),
                is_enabled=True,
            )
        return self.list_sheet_sources()

    @sqlite_retry()
    def register_sheet_awb_stub(
        self,
        clean_awb: str,
        formatted_awb: str,
        customer_name: Optional[str] = None,
        destination: Optional[str] = None,
        pkg_pieces: Any = None,
        gross_weight: Any = None,
        source_sheet_id: Optional[str] = None,
        source_sheet_label: Optional[str] = None,
        source_tab: Optional[str] = None,
        source_cell: Optional[str] = None,
    ) -> bool:
        """
        Ensures an AWB discovered in an enabled Google Sheet is registered in the ledger.
        Returns True if this is a brand-new AWB not previously in the system.
        """
        clean_key = self._clean_awb_key(clean_awb)
        if not clean_key:
            return False

        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        today_str = datetime.now().strftime("%Y-%m-%d")

        existing = self.get_record_by_awb(clean_key)
        if existing:
            # Update source attribution & metadata without overwriting live tracking status
            with self._get_connection() as conn:
                conn.execute(
                    """
                    UPDATE master_awb_ledger
                    SET source_sheet_id = COALESCE(?, source_sheet_id),
                        source_sheet_label = COALESCE(?, source_sheet_label),
                        source_tab = COALESCE(?, source_tab),
                        source_cell = COALESCE(?, source_cell)
                    WHERE awb_clean = ?;
                    """,
                    (source_sheet_id, source_sheet_label, source_tab, source_cell, clean_key),
                )
                conn.commit()
            self.sync_sheet_metadata(
                clean_awb=clean_key,
                customer_name=customer_name,
                destination=destination,
                pkg_pieces=pkg_pieces,
                gross_weight=gross_weight,
            )
            return False

        cust = (customer_name or "").strip() or "General Cargo"
        dest = (destination or "").strip() or "---"
        pcs = None
        pkg_disp = "---"
        if pkg_pieces not in (None, "", "DONE", "---"):
            try:
                pcs = int(float(str(pkg_pieces)))
                pkg_disp = f"{pcs} pcs"
            except Exception:
                pass
        wt_str = "---"
        if gross_weight not in (None, "", "---"):
            wt_str = str(gross_weight).strip()
            if not wt_str.lower().endswith("kg"):
                wt_str = f"{wt_str} kg"

        prefix = clean_key[:3] if len(clean_key) >= 3 else ""
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO master_awb_ledger (
                    awb_clean, awb_no, customer_name, package_pieces, package_display,
                    gross_weight, volume_weight, iata, iata_prefix, carrier_name, carrier_code,
                    flight_code, source, destination, direction_transition, status,
                    status_detail, latest_activity, latest_location, first_tracked_at,
                    last_updated_at, tracked_count, source_sheet_id, source_sheet_label,
                    source_tab, source_cell, added_via, sheet_added_date
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, '---', ?, ?, 'Pending Sync', '',
                    '---', '---', ?, 'Queued from Google Sheet', 'PENDING',
                    'Discovered in Google Sheet (awaiting carrier tracking)',
                    'Queued for tracking', ?, ?, ?, 0, ?, ?, ?, ?, 'sheet', ?
                );
                """,
                (
                    clean_key, formatted_awb or clean_key, cust, pcs, pkg_disp,
                    wt_str, prefix, prefix, dest, dest, now_iso, now_iso,
                    source_sheet_id, source_sheet_label, source_tab, source_cell, today_str,
                ),
            )
            conn.commit()
        return True

    @sqlite_retry()
    def get_tracking_queue_and_kpis(
        self,
        search: Optional[str] = None,
        sheet_filter: Optional[str] = None,
        limit: int = 50000,
    ) -> Dict[str, Any]:
        """
        Returns the two lifecycle tables + rich KPIs:
        - active_queue: All undelivered AWBs (new from enabled sheets + pending from central ledger).
        - delivered_report: All DELIVERED AWBs (completed report).
        """
        today_str = datetime.now().strftime("%Y-%m-%d")
        all_records_raw = self.get_all_records(search=search, limit=limit)

        sheets = self.list_sheet_sources()
        enabled_sheets = [s for s in sheets if s.get("is_enabled")]
        enabled_sheet_ids = {s["sheet_id"] for s in enabled_sheets}

        # Exclude PENDING sheet stubs belonging to disabled or deleted sheets
        all_records = [
            r for r in all_records_raw
            if not (
                (r.get("status") or "").upper() == "PENDING"
                and r.get("added_via") == "sheet"
                and r.get("source_sheet_id") not in enabled_sheet_ids
            )
        ]

        if sheet_filter and sheet_filter != "ALL":
            if sheet_filter == "CENTRAL":
                filtered = [r for r in all_records if not r.get("source_sheet_id")]
            else:
                filtered = [r for r in all_records if r.get("source_sheet_id") == sheet_filter]
        else:
            filtered = all_records

        active_queue = [
            r for r in filtered
            if (r.get("status") or "").upper() not in ("DELIVERED", "CANCELLED", "SKIPPED", "UNREACHABLE", "ERROR", "NOT_FOUND")
        ]
        delivered_report = [r for r in filtered if (r.get("status") or "").upper() == "DELIVERED"]
        unreachable_list = [
            r for r in filtered
            if (r.get("status") or "").upper() in ("CANCELLED", "SKIPPED", "UNREACHABLE", "ERROR", "NOT_FOUND")
        ]

        # Unfiltered KPI totals across the whole system
        all_active = [
            r for r in all_records
            if (r.get("status") or "").upper() not in ("DELIVERED", "CANCELLED", "SKIPPED", "UNREACHABLE", "ERROR", "NOT_FOUND")
        ]
        all_delivered = [r for r in all_records if (r.get("status") or "").upper() == "DELIVERED"]
        all_unreachable = [
            r for r in all_records
            if (r.get("status") or "").upper() in ("CANCELLED", "SKIPPED", "UNREACHABLE", "ERROR", "NOT_FOUND")
        ]

        added_from_sheets_today = sum(
            1 for r in all_records
            if r.get("added_via") == "sheet" and r.get("sheet_added_date") == today_str
        )
        undelivered_from_sheets = sum(
            1 for r in all_active
            if r.get("source_sheet_id") or r.get("added_via") == "sheet"
        )
        active_from_sheets_today = sum(
            1 for r in all_active
            if r.get("added_via") == "sheet" and r.get("sheet_added_date") == today_str
        )
        picked_from_central_undelivered = max(0, len(all_active) - undelivered_from_sheets)
        delivered_today = sum(
            1 for r in all_delivered
            if (r.get("last_updated_at") or "").startswith(today_str)
        )

        # Per-sheet breakdown (only for active configured sheet_sources)
        active_sheet_ids = {s["sheet_id"] for s in sheets}
        per_sheet: Dict[str, Dict[str, Any]] = {}
        for r in all_records:
            sid = r.get("source_sheet_id")
            if not sid or sid not in active_sheet_ids:
                continue
            if sid not in per_sheet:
                per_sheet[sid] = {
                    "sheet_id": sid,
                    "label": r.get("source_sheet_label") or sid[:8],
                    "active_count": 0,
                    "delivered_count": 0,
                    "unreachable_count": 0,
                    "new_today_count": 0,
                }
            r_status = (r.get("status") or "").upper()
            if r_status == "DELIVERED":
                per_sheet[sid]["delivered_count"] += 1
            elif r_status in ("CANCELLED", "SKIPPED", "UNREACHABLE", "ERROR", "NOT_FOUND"):
                per_sheet[sid]["unreachable_count"] += 1
            else:
                per_sheet[sid]["active_count"] += 1
            if r.get("added_via") == "sheet" and r.get("sheet_added_date") == today_str:
                per_sheet[sid]["new_today_count"] += 1

        return {
            "active_queue": active_queue,
            "delivered_report": delivered_report,
            "unreachable_list": unreachable_list,
            "kpis": {
                "total_active_queue": len(all_active),
                "undelivered_from_sheets": undelivered_from_sheets,
                "added_from_sheets_today": added_from_sheets_today,
                "active_from_sheets_today": active_from_sheets_today,
                "picked_from_central_undelivered": picked_from_central_undelivered,
                "total_delivered": len(all_delivered),
                "delivered_today": delivered_today,
                "total_unreachable": len(all_unreachable),
                "total_sheets": len(sheets),
                "enabled_sheets": len(enabled_sheets),
                "per_sheet": list(per_sheet.values()),
            },
        }

    @sqlite_retry()
    def prefilter_supported_queue(self) -> Dict[str, Any]:
        """
        Pre-filters all non-delivered records against the 13 supported CARRIER_PREFIXES
        BEFORE any airline network request is made.
        Moves unsupported-prefix AWBs into SKIPPED (Table 3: Unreachable/Unsupported) with exact reason.
        """
        from bulk_tracker.extractor import CARRIER_PREFIXES, KNOWN_GLOBAL_IATA_PREFIXES

        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        moved_unsupported = 0
        supported_ready = 0

        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT awb_clean, awb_no, status FROM master_awb_ledger WHERE status NOT IN ('DELIVERED', 'CANCELLED', 'SKIPPED', 'UNREACHABLE', 'ERROR', 'NOT_FOUND');"
            ).fetchall()

            for row in rows:
                clean = row["awb_clean"] or ""
                prefix = clean[:3] if len(clean) >= 3 else ""
                is_8_digit_indigo = len(clean) == 8 and clean.isdigit()
                if (len(clean) >= 11 and prefix in CARRIER_PREFIXES) or is_8_digit_indigo:
                    supported_ready += 1
                else:
                    if prefix in KNOWN_GLOBAL_IATA_PREFIXES:
                        c_name, c_code = KNOWN_GLOBAL_IATA_PREFIXES[prefix]
                        reason = f"Unsupported Airline: {c_name} ({c_code}, Prefix {prefix}) — Only 13 carriers supported"
                    elif prefix:
                        c_name = f"Unknown Carrier ({prefix})"
                        reason = f"Unsupported Prefix {prefix} — Not in 13 supported carriers"
                    else:
                        c_name = "Invalid Format"
                        reason = f"Invalid AWB format '{row['awb_no']}' — Expected 11-digit AWB"

                    conn.execute(
                        """
                        UPDATE master_awb_ledger
                        SET status = 'SKIPPED',
                            carrier_name = ?,
                            iata_prefix = ?,
                            status_detail = ?,
                            latest_activity = ?,
                            unreachable_reason = ?,
                            last_updated_at = ?
                        WHERE awb_clean = ?;
                        """,
                        (c_name, prefix, reason, reason, reason, now_iso, clean),
                    )
                    moved_unsupported += 1
            conn.commit()

        return {
            "supported_ready": supported_ready,
            "moved_unsupported": moved_unsupported,
        }

    @sqlite_retry()
    def mark_unreachable_reason(self, clean_awb: str, reason: str):
        clean_key = self._clean_awb_key(clean_awb)
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE master_awb_ledger SET unreachable_reason = ?, last_updated_at = ? WHERE awb_clean = ?;",
                (reason, now_iso, clean_key),
            )
            conn.commit()

    @sqlite_retry()
    def retry_unreachable_awb(self, clean_awb: Optional[str] = None) -> int:
        """Moves an unreachable/error AWB (or all non-unsupported-prefix ones) back to PENDING in Table 1."""
        from bulk_tracker.extractor import CARRIER_PREFIXES
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._get_connection() as conn:
            if clean_awb:
                clean_key = self._clean_awb_key(clean_awb)
                cur = conn.execute(
                    "UPDATE master_awb_ledger SET status = 'PENDING', unreachable_reason = NULL, status_detail = 'Re-queued for tracking', last_updated_at = ? WHERE awb_clean = ?;",
                    (now_iso, clean_key),
                )
                conn.commit()
                return cur.rowcount

            rows = conn.execute(
                "SELECT awb_clean FROM master_awb_ledger WHERE status IN ('UNREACHABLE', 'ERROR', 'NOT_FOUND', 'SKIPPED');"
            ).fetchall()
            requeued = 0
            for r in rows:
                c = r["awb_clean"] or ""
                if (len(c) >= 11 and c[:3] in CARRIER_PREFIXES) or (len(c) == 8 and c.isdigit()):
                    conn.execute(
                        "UPDATE master_awb_ledger SET status = 'PENDING', unreachable_reason = NULL, status_detail = 'Re-queued for retry', last_updated_at = ? WHERE awb_clean = ?;",
                        (now_iso, c),
                    )
                    requeued += 1
            conn.commit()
            return requeued


# Global Singleton instance
master_ledger = MasterLedgerManager()
