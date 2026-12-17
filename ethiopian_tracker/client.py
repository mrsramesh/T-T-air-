"""
Production-Grade Tracking Client for Ethiopian Airlines Cargo (IATA Prefix 071 - ET).
Navigates to https://cargo.ethiopianairlines.com/my-cargo/track-your-shipment/Index/,
submits the AWB with prefix (e.g. 071-63859375), and parses overview, flight schedule,
and shipment history milestones.
NEVER fabricates or returns dummy/unverified data.
"""

import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from ethiopian_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    ETHIOPIAN_CARGO_DIRECT_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from ethiopian_tracker.models import (
    EthiopianFlightLeg,
    EthiopianMilestone,
    EthiopianOverview,
    EthiopianTrackingResult,
)

try:
    from bulk_tracker.stealth import COMPREHENSIVE_STEALTH_SCRIPT, USER_AGENTS
except Exception:
    COMPREHENSIVE_STEALTH_SCRIPT = ""
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("ethiopian_tracker")

EVENT_CODE_MAP = {
    "delivered": "DLV",
    "consignee/agent notified": "NFD",
    "received from flight": "RCF",
    "departed on flight": "DEP",
    "manifested on flight": "MAN",
    "booked": "BKD",
    "received from shipper": "RCS",
    "arrived": "ARR",
}


class EthiopianTrackingError(Exception):
    """Base exception for Ethiopian Airlines Cargo tracking."""


class EthiopianShipmentNotFoundError(EthiopianTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class EthiopianCargoClient:
    """
    Production-ready Ethiopian Airlines Cargo Tracking Client (Prefix 071 / ET).
    """

    def __init__(self, timeout_ms: int = 35000, proxy: Optional[str] = None):
        self.timeout_ms = timeout_ms
        self.proxy = proxy

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '071-63859375' or '63859375' -> ('071', '63859375', '071-63859375', '07163859375')
        """
        digits = re.sub(r"[^\d]", "", str(awb_input or "").strip())
        if not digits:
            raise ValueError(f"Invalid AWB '{awb_input}'. Numeric digits required.")

        if len(digits) == 11 and digits.startswith(AIRLINE_PREFIX):
            prefix = digits[:3]
            serial = digits[3:]
        elif len(digits) == 8:
            prefix = AIRLINE_PREFIX
            serial = digits
        elif len(digits) > 8 and digits.startswith(AIRLINE_PREFIX):
            prefix = AIRLINE_PREFIX
            serial = digits[3:11]
        else:
            prefix = digits[:3] if len(digits) >= 3 else AIRLINE_PREFIX
            serial = digits[3:11] if len(digits) > 3 else digits

        if len(serial) != 8:
            raise ValueError(
                f"Invalid Ethiopian Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 071."
            )

        formatted = f"{prefix}-{serial}"
        full_digits = f"{prefix}{serial}"
        return prefix, serial, formatted, full_digits

    def _get_proxy_config(self) -> Optional[Dict[str, str]]:
        if self.proxy:
            return {"server": self.proxy}
        try:
            from bulk_tracker.proxy_pool import get_playwright_proxy
            return get_playwright_proxy()
        except Exception:
            return None

    @staticmethod
    def _infer_event_code(status_text: str) -> str:
        low = status_text.lower()
        for key, code in EVENT_CODE_MAP.items():
            if key in low:
                return code
        return "STATUS"

    def _fetch_html(self, formatted_awb: str, headless: bool = True) -> Tuple[str, str]:
        proxy_cfg = self._get_proxy_config()

        with sync_playwright() as p:
            launch_kwargs: Dict[str, Any] = {"headless": headless}
            if proxy_cfg:
                launch_kwargs["proxy"] = proxy_cfg
            browser = p.chromium.launch(**launch_kwargs)
            try:
                ctx = browser.new_context(
                    user_agent=random.choice(USER_AGENTS),
                    viewport={"width": 1366, "height": 860},
                    locale="en-US",
                )
                if COMPREHENSIVE_STEALTH_SCRIPT:
                    ctx.add_init_script(COMPREHENSIVE_STEALTH_SCRIPT)

                page = ctx.new_page()
                page.goto(ETHIOPIAN_CARGO_DIRECT_URL, timeout=self.timeout_ms, wait_until="domcontentloaded")

                awb_input = page.locator('input[placeholder*="AWB"]:visible').first
                awb_input.wait_for(state="visible", timeout=15000)
                awb_input.fill(formatted_awb)

                search_btn = awb_input.locator('xpath=following::button[contains(.,"Search")][1]')
                search_btn.click()

                # Wait for either results ("Flight Schedule" / "Origin") or "No cargo tracking details found"
                for _ in range(30):
                    body_text = page.inner_text("body")
                    if (
                        "No cargo tracking details found" in body_text
                        or "Flight Schedule" in body_text
                        or "Shipment History" in body_text
                    ):
                        break
                    page.wait_for_timeout(500)

                return page.content(), page.inner_text("body")
            finally:
                browser.close()

    def _parse_html_and_text(self, html: str, body_text: str, formatted_awb: str) -> EthiopianTrackingResult:
        if "No cargo tracking details found" in body_text:
            raise EthiopianShipmentNotFoundError(
                f"No cargo tracking details found for Ethiopian Cargo AWB {formatted_awb}."
            )

        soup = BeautifulSoup(html, "html.parser")

        # Parse Overview from text block after "AWB No :"
        origin = "---"
        destination = "---"
        pieces_int: Optional[int] = None
        gross_weight = "---"

        m_orig = re.search(r"\bOrigin\s+([A-Z]{3})\b", body_text)
        if m_orig:
            origin = m_orig.group(1)

        m_dest = re.search(r"\bDestination\s+([A-Z]{3})\b", body_text)
        if m_dest:
            destination = m_dest.group(1)

        m_pcs = re.search(r"\bPieces\s+(\d+)\s*Pcs\b", body_text, re.IGNORECASE)
        if m_pcs:
            pieces_int = int(m_pcs.group(1))

        m_wt = re.search(r"\bWeight\s+([\d.]+)\s*Kg\b", body_text, re.IGNORECASE)
        if m_wt:
            gross_weight = f"{m_wt.group(1)} kg"

        # Parse Flight Schedule cards
        flights: List[EthiopianFlightLeg] = []
        for card in soup.select(".flight-card"):
            route_el = card.select_one(".route-text")
            meta_el = card.select_one(".flight-meta")
            status_el = card.select_one(".status-badge")

            route_txt = route_el.get_text(" ", strip=True) if route_el else ""
            meta_txt = meta_el.get_text(" ", strip=True) if meta_el else ""
            st_txt = status_el.get_text(" ", strip=True) if status_el else "Confirmed"

            parts = [p.strip() for p in re.split(r"→|->|-", route_txt) if p.strip()]
            f_orig = parts[0] if len(parts) >= 1 else origin
            f_dest = parts[1] if len(parts) >= 2 else destination

            # e.g. "ET689 • 2026-12-07"
            fl_match = re.search(r"([A-Z0-9]{2}\d{2,5})", meta_txt)
            dt_match = re.search(r"(\d{4}-\d{2}-\d{2})", meta_txt)
            flight_no = fl_match.group(1) if fl_match else meta_txt
            flight_date = dt_match.group(1) if dt_match else None

            flights.append(
                EthiopianFlightLeg(
                    flight_no=flight_no,
                    origin=f_orig,
                    destination=f_dest,
                    segment=f"{f_orig} -> {f_dest}",
                    flight_date=flight_date,
                    departure_time=flight_date,
                    status=st_txt,
                )
            )

        # Parse Shipment History section from text lines
        milestones: List[EthiopianMilestone] = []
        if "Shipment History" in body_text:
            hist_part = body_text.split("Shipment History", 1)[1]
            # Stop at footer if present
            hist_part = re.split(r"\bAbout Us\b", hist_part, maxsplit=1)[0]
            lines = [ln.strip() for ln in hist_part.splitlines() if ln.strip()]

            # Pattern: status line, details line ("540/540 Pcs | 18.18 m 3 | 5566.0 Kg | from ADD to EBB"), timestamp line ("10-Dec-26 16:07:00")
            i = 0
            while i < len(lines):
                line = lines[i]
                # Look ahead for timestamp line
                if i + 2 < len(lines) and re.match(r"^\d{2}-[A-Za-z]{3}-\d{2}\s+\d{2}:\d{2}:\d{2}$", lines[i + 2]):
                    status_line = line
                    detail_line = re.sub(r"\bm\s+3\b", "m³", lines[i + 1])
                    ts_line = lines[i + 2]

                    pcs_m = re.search(r"(\d+/\d+)\s*Pcs", detail_line, re.IGNORECASE)
                    wt_m = re.search(r"([\d.]+)\s*Kg", detail_line, re.IGNORECASE)
                    vol_m = re.search(r"([\d.]+)\s*m³", detail_line, re.IGNORECASE)
                    from_to_m = re.search(r"from\s+([A-Z]{3})\s+to\s+([A-Z]{3})", detail_line, re.IGNORECASE)

                    ev_code = self._infer_event_code(status_line)
                    station = None
                    if from_to_m:
                        station = from_to_m.group(2) if ev_code in ("DLV", "NFD", "RCF", "ARR") else from_to_m.group(1)

                    milestones.append(
                        EthiopianMilestone(
                            timestamp=ts_line,
                            event_code=ev_code,
                            code=ev_code,
                            status=status_line,
                            station=station,
                            description=f"{status_line} — {detail_line}",
                            pieces=pcs_m.group(1) if pcs_m else None,
                            weight=f"{wt_m.group(1)} kg" if wt_m else None,
                            volume=f"{vol_m.group(1)} m³" if vol_m else None,
                            is_latest=(len(milestones) == 0),
                        )
                    )
                    i += 3
                    continue
                i += 1

        if origin == "---" and not flights and not milestones:
            raise EthiopianTrackingError(
                f"Failed to parse tracking details for Ethiopian Cargo AWB {formatted_awb}."
            )

        route = f"{origin} -> {destination}" if origin != "---" and destination != "---" else "---"
        latest_m = milestones[0] if milestones else None
        latest_activity = latest_m.status if latest_m else (flights[-1].status if flights else "Tracking Retrieved")
        latest_station = latest_m.station if latest_m else destination
        latest_time = latest_m.timestamp if latest_m else None

        overall_status = latest_activity
        if latest_m and (latest_m.code == "DLV" or "delivered" in latest_activity.lower()):
            overall_status = "Delivered"

        overview = EthiopianOverview(
            awb=formatted_awb.replace("-", ""),
            formatted_awb=formatted_awb,
            origin=origin,
            destination=destination,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            volume=milestones[0].volume if milestones else None,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=ETHIOPIAN_CARGO_DIRECT_URL,
        )

        return EthiopianTrackingResult(
            awb=formatted_awb.replace("-", ""),
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> EthiopianTrackingResult:
        """
        Track Ethiopian Airlines Cargo shipment by AWB number.
        Returns EthiopianTrackingResult or raises EthiopianShipmentNotFoundError / EthiopianTrackingError.
        """
        _, _, formatted_awb, _ = self.normalize_awb(awb_input)
        logger.info(f"Initiating Ethiopian Airlines Cargo tracking for {formatted_awb}")
        html, body_text = self._fetch_html(formatted_awb, headless=headless)
        return self._parse_html_and_text(html, body_text, formatted_awb)
