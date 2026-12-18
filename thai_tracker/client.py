"""
Production-Grade Tracking Client for Thai Airways Cargo (IATA Prefix 217 - TG).
Uses Track-Trace (https://www.track-trace.com/aircargo) -> Track direct ->
Thai Cargo SkyChain portal (https://chorus.thaicargo.com/skychain/app) in
headless Playwright mode, parsing summary, flight legs, and status history.
NEVER fabricates or returns dummy/unverified data.
"""

import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from thai_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    THAI_CARGO_DIRECT_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from thai_tracker.models import (
    ThaiFlightLeg,
    ThaiMilestone,
    ThaiOverview,
    ThaiTrackingResult,
)

try:
    from bulk_tracker.stealth import COMPREHENSIVE_STEALTH_SCRIPT, USER_AGENTS
except Exception:
    COMPREHENSIVE_STEALTH_SCRIPT = ""
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("thai_tracker")

EVENT_CODE_MAP = {
    "delivered": "DLV",
    "notified": "NFD",
    "arrived": "ARR",
    "received from flight": "RCF",
    "departed": "DEP",
    "manifested": "MAN",
    "received from shipper": "RCS",
    "booking confirmed": "BKD",
    "booked": "BKD",
}


class ThaiTrackingError(Exception):
    """Base exception for Thai Airways Cargo tracking."""


class ThaiShipmentNotFoundError(ThaiTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class ThaiCargoClient:
    """
    Production-ready Thai Airways Cargo Tracking Client (Prefix 217 / TG).
    """

    def __init__(self, timeout_ms: int = 35000, proxy: Optional[str] = None):
        self.timeout_ms = timeout_ms
        self.proxy = proxy

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '217-11075046' or '11075046' -> ('217', '11075046', '217-11075046', '21711075046')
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
                f"Invalid Thai Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 217."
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

    def _fetch_via_track_trace(self, formatted_awb: str, headless: bool = True) -> Tuple[str, str]:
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
                page.goto(TRACK_TRACE_AIRCARGO_URL, timeout=self.timeout_ms, wait_until="domcontentloaded")

                tt_input = page.locator('#wc-multi-form-input, input[placeholder*="Enter number"]').first
                tt_input.wait_for(state="visible", timeout=15000)
                tt_input.fill(formatted_awb)

                direct_btn = page.locator(
                    '#wc-multi-form-button_direct, button:has-text("Track direct"), input[value*="Track direct"]'
                ).first

                with ctx.expect_page(timeout=15000) as popup_info:
                    direct_btn.click()

                popup = popup_info.value
                popup.wait_for_load_state("networkidle", timeout=25000)
                popup.wait_for_timeout(1500)
                return popup.content(), popup.inner_text("body")
            finally:
                browser.close()

    def _parse_html_and_text(self, html: str, body_text: str, formatted_awb: str) -> ThaiTrackingResult:
        low_txt = body_text.lower()
        if "please check the air waybill" in low_txt or "no records found" in low_txt:
            raise ThaiShipmentNotFoundError(
                f"No tracking information found for Thai Airways Cargo AWB {formatted_awb}."
            )

        soup = BeautifulSoup(html, "html.parser")
        rows = soup.find_all("tr")

        origin = "---"
        destination = "---"
        pieces_int: Optional[int] = None
        gross_weight = "---"
        volume: Optional[str] = None
        nature_of_goods: Optional[str] = None
        product_name = "General Freight"
        shc_code: Optional[str] = None

        flights_map: Dict[str, ThaiFlightLeg] = {}
        milestones: List[ThaiMilestone] = []

        for tr in rows:
            cells = [c.get_text(" ", strip=True).replace("\xa0", " ").strip() for c in tr.find_all(["td", "th"])]
            cells = [c for c in cells if c != ""]
            if not cells:
                continue

            # Summary row: starts with formatted_awb (e.g. "217-11075046")
            if cells[0] == formatted_awb and len(cells) >= 6:
                origin = cells[1] if len(cells) > 1 else "---"
                destination = cells[2] if len(cells) > 2 else "---"
                if len(cells) > 3 and cells[3].isdigit():
                    pieces_int = int(cells[3])
                if len(cells) > 4:
                    gross_weight = f"{cells[4]} kg"
                if len(cells) > 5:
                    volume = f"{cells[5]} m³"
                if len(cells) > 6:
                    nature_of_goods = cells[6]
                if len(cells) > 7:
                    product_name = cells[7]
                if len(cells) > 8:
                    shc_code = cells[8]
                continue

            # Milestone / Flight row: Station (3 letters), Status Date, Status, Flight Details, Pieces, Weight
            if len(cells) >= 4 and re.match(r"^[A-Z]{3}$", cells[0]) and re.search(r"\d{2}\s+[A-Z]{3}\s+\d{4}", cells[1]):
                station = cells[0]
                status_date = cells[1]
                status_txt = cells[2]
                flight_details = cells[3]
                m_pcs = cells[4] if len(cells) > 4 else None
                m_wt = cells[5] if len(cells) > 5 else None

                # Parse Flight Details: e.g. "TG0316, 20 DEC 2026, STD 00:20, DEL-BKK, STA - 20 DEC 2026 - 06:05"
                fl_m = re.search(r"\b([A-Z]{2}\d{3,4})\b", flight_details)
                flight_no = fl_m.group(1) if fl_m else None
                seg_m = re.search(r"\b([A-Z]{3})-([A-Z]{3})\b", flight_details)
                std_m = re.search(r"STD\s+(\d{2}:\d{2})", flight_details)
                sta_m = re.search(r"STA\s*-?\s*([^\n,]+)$", flight_details)
                dt_m = re.search(r"\b(\d{1,2}\s+[A-Z]{3}\s+\d{4})\b", flight_details)

                if flight_no and flight_no not in flights_map:
                    f_orig = seg_m.group(1) if seg_m else station
                    f_dest = seg_m.group(2) if seg_m else destination
                    f_date = dt_m.group(1) if dt_m else status_date
                    dep_str = f"{f_date} {std_m.group(1)}".strip() if std_m else f_date
                    arr_str = sta_m.group(1).strip() if sta_m else None
                    flights_map[flight_no] = ThaiFlightLeg(
                        flight_no=flight_no,
                        origin=f_orig,
                        destination=f_dest,
                        segment=f"{f_orig} -> {f_dest}",
                        flight_date=f_date,
                        departure_time=dep_str,
                        arrival_time=arr_str,
                        pieces=m_pcs,
                        weight=m_wt,
                        status=status_txt,
                    )

                ev_code = self._infer_event_code(status_txt)
                milestones.append(
                    ThaiMilestone(
                        timestamp=status_date,
                        event_code=ev_code,
                        code=ev_code,
                        status=status_txt,
                        station=station,
                        description=flight_details or status_txt,
                        flight_no=flight_no,
                        pieces=m_pcs,
                        weight=m_wt,
                        is_latest=False,
                    )
                )

        if origin == "---" and not milestones:
            raise ThaiShipmentNotFoundError(
                f"No tracking details parsed for Thai Airways Cargo AWB {formatted_awb}."
            )

        if milestones:
            milestones[0].is_latest = True

        route = f"{origin} -> {destination}" if origin != "---" and destination != "---" else "---"
        flights = list(flights_map.values())
        latest_m = milestones[0] if milestones else None
        latest_activity = latest_m.status if latest_m else "Tracking Retrieved"
        latest_station = latest_m.station if latest_m else origin
        latest_time = latest_m.timestamp if latest_m else None
        overall_status = "Delivered" if (latest_m and latest_m.code == "DLV") else latest_activity

        overview = ThaiOverview(
            awb=formatted_awb.replace("-", ""),
            formatted_awb=formatted_awb,
            origin=origin,
            destination=destination,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            volume=volume,
            nature_of_goods=nature_of_goods,
            product_name=product_name,
            shc_code=shc_code,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=THAI_CARGO_DIRECT_URL,
        )

        return ThaiTrackingResult(
            awb=formatted_awb.replace("-", ""),
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> ThaiTrackingResult:
        """
        Track Thai Airways Cargo shipment by AWB number.
        Returns ThaiTrackingResult or raises ThaiShipmentNotFoundError / ThaiTrackingError.
        """
        _, _, formatted_awb, _ = self.normalize_awb(awb_input)
        logger.info(f"Initiating Thai Airways Cargo tracking for {formatted_awb}")
        html, body_text = self._fetch_via_track_trace(formatted_awb, headless=headless)
        return self._parse_html_and_text(html, body_text, formatted_awb)
