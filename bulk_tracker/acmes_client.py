"""
ACMES Cargo Terminal Intelligence Client
Delhi Indira Gandhi International Airport (DIAL / GMR Cargo & CELEBI / DCSC)
Real-time tracking for Export Cargo: Carting (TDG/BAG), Customs Shipping Bills,
Payments/Terminal Charges, X-Ray Screening, ULD Loading, and EGM Departure Manifests.
"""

import json
import logging
import re
import urllib.request
import urllib.error
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("bulk_tracker.acmes_client")

ACMES_PAGE_URL = "https://www.acmes.in/Live/ExportCargoTracking.aspx"
DEFAULT_ASHX_URL = "https://www.acmes.in/Live/ajaxpro/ExportCargoTracking,App_Web_efrme2f0.ashx"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


def _extract_bracket(s: str, start_idx: int) -> Tuple[Optional[str], int]:
    """Extracts a balanced bracket or paren substring, accounting for string literals and escapes."""
    if start_idx < 0 or start_idx >= len(s):
        return None, len(s)
    open_c = s[start_idx]
    close_c = "]" if open_c == "[" else (")" if open_c == "(" else "}")
    depth = 0
    in_str = False
    escape = False
    for i in range(start_idx, len(s)):
        c = s[i]
        if escape:
            escape = False
            continue
        if c == "\\":
            escape = True
            continue
        if c == '"':
            in_str = not in_str
            continue
        if not in_str:
            if c == open_c:
                depth += 1
            elif c == close_c:
                depth -= 1
                if depth == 0:
                    return s[start_idx : i + 1], i + 1
    return None, len(s)


class ACMESClient:
    """Production client for ACMES Delhi Airport Export Cargo Tracking."""

    def __init__(self):
        self._cached_ashx_url: Optional[str] = None
        self._last_resolved_at: Optional[datetime] = None

    def resolve_ashx_endpoint(self, force_refresh: bool = False) -> str:
        """Dynamically scrapes the page to locate the compiled AjaxPro ASHX handler."""
        if not force_refresh and self._cached_ashx_url:
            return self._cached_ashx_url

        try:
            req = urllib.request.Request(
                ACMES_PAGE_URL,
                headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                html = resp.read().decode("utf-8", errors="ignore")

            m = re.search(r"(/Live/ajaxpro/ExportCargoTracking,[^\"']+\.ashx)", html)
            if m:
                discovered = "https://www.acmes.in" + m.group(1)
                self._cached_ashx_url = discovered
                self._last_resolved_at = datetime.now()
                logger.info(f"Discovered live ACMES ASHX endpoint: {discovered}")
                return discovered
        except Exception as e:
            logger.warning(f"Could not resolve dynamic ACMES ASHX endpoint: {e}. Using default.")

        self._cached_ashx_url = DEFAULT_ASHX_URL
        return DEFAULT_ASHX_URL

    def parse_ajaxpro_dataset(self, raw_str: str) -> List[List[Dict[str, Any]]]:
        """Parses AjaxPro DataSet text into structured list of DataTables."""
        pos = 0
        target = "new Ajax.Web.DataTable("
        tables: List[List[Dict[str, Any]]] = []

        while True:
            idx = raw_str.find(target, pos)
            if idx == -1:
                break
            paren_start = idx + len(target) - 1
            args_str, next_pos = _extract_bracket(raw_str, paren_start)
            pos = next_pos
            if not args_str:
                break

            inner = args_str[1:-1].strip()
            first_open = inner.find("[")
            if first_open == -1:
                tables.append([])
                continue

            first_bracket, after_first = _extract_bracket(inner, first_open)
            if not first_bracket:
                tables.append([])
                continue

            second_open = inner.find("[", after_first)
            if second_open == -1:
                tables.append([])
                continue

            second_bracket, _ = _extract_bracket(inner, second_open)
            if not second_bracket:
                tables.append([])
                continue

            try:
                cols = json.loads(first_bracket)
                rows = json.loads(second_bracket)
                col_names = [c[0] for c in cols if isinstance(c, (list, tuple)) and len(c) > 0]
                table_rows = []
                for r in rows:
                    row_dict = {}
                    for col_idx, col_name in enumerate(col_names):
                        row_dict[col_name] = r[col_idx] if col_idx < len(r) else None
                    table_rows.append(row_dict)
                tables.append(table_rows)
            except Exception as e:
                logger.debug(f"Error parsing DataTable bracket: {e}")
                tables.append([])

        return tables

    def track_export_awb(self, awb_input: str, cto: str = "CELEBI") -> Dict[str, Any]:
        """
        Queries ACMES for export cargo status.
        awb_input: e.g. '08039329581' or '080-39329581'
        cto: 'CELEBI' (GMR AERO) or 'DCSC'
        """
        raw_clean = re.sub(r"[^0-9]", "", str(awb_input or ""))
        if len(raw_clean) < 7:
            return {
                "status": "error",
                "message": "Invalid AWB number. Please enter at least 7-11 numeric digits.",
                "found": False,
                "awb_raw": awb_input,
                "awb_clean": raw_clean,
            }

        awb_formatted = f"{raw_clean[:3]}-{raw_clean[3:]}" if len(raw_clean) == 11 else raw_clean
        cto_code = cto.upper() if cto else "CELEBI"
        cto_label = "GMR AERO (CELEBI)" if cto_code == "CELEBI" else ("DCSC" if cto_code == "DCSC" else cto_code)

        endpoint = self.resolve_ashx_endpoint()
        headers = {
            "User-Agent": USER_AGENT,
            "Content-Type": "text/plain; charset=utf-8",
            "X-AjaxPro-Method": "GetExportAWBStatus",
            "Accept": "*/*",
            "Referer": ACMES_PAGE_URL,
        }
        body = json.dumps({"awbno": raw_clean}).encode("utf-8")

        response_text = ""
        try:
            req = urllib.request.Request(endpoint, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                response_text = resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as he:
            if he.code == 404:
                # Endpoint might have recompiled; refresh and retry once
                endpoint = self.resolve_ashx_endpoint(force_refresh=True)
                req = urllib.request.Request(endpoint, data=body, headers=headers)
                with urllib.request.urlopen(req, timeout=15) as resp:
                    response_text = resp.read().decode("utf-8", errors="ignore")
            else:
                raise

        tables = self.parse_ajaxpro_dataset(response_text)

        # Map to semantic named tables:
        # Table 0: Activity / Consignment Details (TDG, BAG, Exit)
        # Table 1: Shipping Bill Details
        # Table 2: Payment Details (TC)
        # Table 3: Loading Details (ULD)
        # Table 4: Commodity / AWB Details
        # Table 5: EGM Manifest Details
        # Table 6: Location Details
        # Table 7: X-Ray Screening Details
        activity_details = tables[0] if len(tables) > 0 else []
        sb_details = tables[1] if len(tables) > 1 else []
        payment_details = tables[2] if len(tables) > 2 else []
        loading_details = tables[3] if len(tables) > 3 else []
        commodity_details = tables[4] if len(tables) > 4 else []
        egm_details = tables[5] if len(tables) > 5 else []
        location_details = tables[6] if len(tables) > 6 else []
        xray_details = tables[7] if len(tables) > 7 else []

        has_data = any(len(t) > 0 for t in tables)

        # Compute summary metrics & stage
        dest = ""
        pkgs = 0
        gross_wt = 0.0
        chargable_wt = 0.0
        desc = ""
        comm_code = ""

        if commodity_details:
            c0 = commodity_details[0]
            dest = str(c0.get("DSTNTN") or "").strip()
            pkgs = int(c0.get("NO_OF_PKGS") or 0)
            gross_wt = float(c0.get("GRSS_WGHT") or 0.0)
            chargable_wt = float(c0.get("CHRGBL_WGHT") or 0.0)
            desc = str(c0.get("COMM_DESC") or "").strip()
            comm_code = str(c0.get("COMM_TYP") or "").strip()
        elif activity_details:
            a0 = activity_details[0]
            dest = str(a0.get("DSTNTN") or "").strip()
            pkgs = int(a0.get("ACTL_PKGS") or 0)
            gross_wt = float(a0.get("ACTL_GRSS_WGHT") or 0.0)
            chargable_wt = float(a0.get("ACTL_CHRGBL_WGHT") or 0.0)

        # Flight info
        flt_no = ""
        flt_dt = ""
        egm_no = ""
        if egm_details:
            e0 = egm_details[0]
            flt_no = str(e0.get("RLS_FLT_NO") or "").strip()
            flt_dt = str(e0.get("RLS_FLT_DT") or "").strip()
            egm_no = str(e0.get("EGM_NO") or "").strip()
        elif loading_details:
            l0 = loading_details[0]
            flt_no = str(l0.get("FLT_NO") or "").strip()
            flt_dt = str(l0.get("FLT_DT") or "").strip()

        # Terminal stage
        stage = "NOT_FOUND"
        stage_desc = "No terminal records located for this AWB"
        stage_badge = "badge-rose"

        if has_data:
            if egm_details:
                stage = "EGM_RELEASED"
                stage_desc = f"EGM Manifested #{egm_no} (Flight {flt_no} on {flt_dt})"
                stage_badge = "badge-emerald"
            elif loading_details:
                stage = "ULD_LOADED"
                stage_desc = f"Loaded into {len(loading_details)} ULD(s) for flight {flt_no}"
                stage_badge = "badge-sky"
            elif xray_details:
                stage = "XRAY_PASSED"
                stage_desc = "Security X-Ray Screening Completed"
                stage_badge = "badge-sky"
            elif activity_details and activity_details[0].get("BAG_ACCPTNC_DTTM"):
                stage = "BAG_ACCEPTED"
                stage_desc = f"BAG Acceptance at {activity_details[0].get('BAG_ACCPTNC_DTTM')}"
                stage_badge = "badge-sky"
            elif activity_details and activity_details[0].get("TDG_ACCPTNC_DTTM"):
                stage = "TDG_ACCEPTED"
                stage_desc = f"Carted / TDG Acceptance at {activity_details[0].get('TDG_ACCPTNC_DTTM')}"
                stage_badge = "badge-amber"
            else:
                stage = "REGISTERED"
                stage_desc = "Terminal Entry Registered"
                stage_badge = "badge-neutral"

        # Payments sum
        total_payment = 0.0
        for p in payment_details:
            try:
                total_payment += float(p.get("AMNT") or 0.0)
            except Exception:
                pass

        # X-Ray summary
        xray_cleared = len(xray_details) > 0
        xray_summary = ""
        if xray_cleared:
            x0 = xray_details[0]
            xray_summary = f"Cleared · Mach {x0.get('MCH_CD', '-')} · Insp {x0.get('USR_NM', '-')} ({x0.get('TM_STMP', '')})"

        return {
            "status": "success",
            "found": has_data,
            "awb": awb_formatted,
            "awb_clean": raw_clean,
            "cto": cto_code,
            "cto_name": cto_label,
            "tracked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "summary": {
                "destination": dest or "---",
                "origin": "DEL (Delhi IGI Airport)",
                "packages": pkgs,
                "gross_weight": round(gross_wt, 2),
                "chargable_weight": round(chargable_wt, 2),
                "commodity_code": comm_code,
                "commodity_description": desc or "General Cargo",
                "flight_no": flt_no or "---",
                "flight_date": flt_dt or "---",
                "egm_no": egm_no or "---",
                "stage": stage,
                "stage_description": stage_desc,
                "stage_badge": stage_badge,
                "total_payment_inr": round(total_payment, 2),
                "payment_count": len(payment_details),
                "xray_cleared": xray_cleared,
                "xray_summary": xray_summary,
                "uld_count": len(loading_details),
                "sb_count": len(sb_details),
            },
            "tables": {
                "awb_details": commodity_details,
                "activity_details": activity_details,
                "payment_details": payment_details,
                "loading_details": loading_details,
                "egm_details": egm_details,
                "sb_details": sb_details,
                "location_details": location_details,
                "xray_details": xray_details,
            },
            "raw_response_preview": response_text[:1000] if response_text else "",
        }


acmes_client = ACMESClient()
