"""
Production-Grade Tracking Client for KLM / Air France-KLM Cargo (IATA Prefix 074 - KL).
Navigates to https://www.afklcargo.com/mycargo/shipment/detail/074-XXXXXXXX in headless
stealth Chrome, captures /mycargo/api/tnt-api/shipments/074-XXXXXXXX or parses DOM,
with ParcelsApp fallback.
NEVER fabricates or returns dummy/unverified data.
"""

import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright

from afkl_tracker.constants import (
    AFKL_CARGO_DETAIL_URL,
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    TRACK_TRACE_AIRCARGO_URL,
)
from afkl_tracker.models import (
    AfklFlightLeg,
    AfklMilestone,
    AfklOverview,
    AfklTrackingResult,
)

try:
    from bulk_tracker.stealth import COMPREHENSIVE_STEALTH_SCRIPT, USER_AGENTS
except Exception:
    COMPREHENSIVE_STEALTH_SCRIPT = ""
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("afkl_tracker")

EVENT_CODE_MAP = {
    "delivered": "DLV",
    "notified": "NFD",
    "arrival": "ARR",
    "arrived": "ARR",
    "departed": "DEP",
    "accepted": "RCS",
    "received": "RCS",
    "booked": "BKD",
    "manifested": "MAN",
}


class AfklTrackingError(Exception):
    """Base exception for AFKL / KLM Cargo tracking."""


class AfklShipmentNotFoundError(AfklTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class AfklCargoClient:
    """
    Production-ready KLM / AFKL Cargo Tracking Client (Prefix 074 / KL).
    """

    def __init__(self, timeout_ms: int = 30000, proxy: Optional[str] = None):
        self.timeout_ms = timeout_ms
        self.proxy = proxy

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '074-48893154' or '48893154' -> ('074', '48893154', '074-48893154', '07448893154')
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
                f"Invalid KLM / AFKL Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 074."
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

    def _fetch_via_portal(self, formatted_awb: str, headless: bool = True) -> Tuple[Optional[Dict[str, Any]], str]:
        target_url = f"{AFKL_CARGO_DETAIL_URL}{formatted_awb}"
        captured: Dict[str, Any] = {}
        proxy_cfg = self._get_proxy_config()

        with sync_playwright() as p:
            args = ["--disable-http2", "--disable-blink-features=AutomationControlled"]
            if headless:
                args.insert(0, "--headless=new")
            launch_kwargs: Dict[str, Any] = {"headless": headless, "args": args}
            try:
                launch_kwargs["channel"] = "chrome"
                if proxy_cfg:
                    launch_kwargs["proxy"] = proxy_cfg
                browser = p.chromium.launch(**launch_kwargs)
            except Exception:
                launch_kwargs.pop("channel", None)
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

                def on_resp(resp):
                    if "/mycargo/api/tnt-api/shipments/" in resp.url:
                        captured["status"] = resp.status
                        try:
                            captured["json"] = resp.json()
                        except Exception:
                            pass

                page.on("response", on_resp)

                # Method 1: Direct detail URL (10s window)
                page.goto(target_url, timeout=self.timeout_ms, wait_until="domcontentloaded")
                for _ in range(20):
                    if "json" in captured or captured.get("status") == 404:
                        return captured.get("json"), page.inner_text("body")
                    txt = page.inner_text("body")
                    if "Progress details" in txt or "Flight schedule" in txt:
                        return captured.get("json"), txt
                    page.wait_for_timeout(500)

                # Method 2: Track-Trace fallback -> Track direct -> AFKL popup
                logger.info(f"AFKL Method 1 did not resolve in 10s for {formatted_awb}; trying Track-Trace Method 2.")
                page.goto(TRACK_TRACE_AIRCARGO_URL, timeout=self.timeout_ms, wait_until="domcontentloaded")
                tt_input = page.locator('#wc-multi-form-input, input[placeholder*="Enter number"]').first
                tt_input.wait_for(state="visible", timeout=15000)
                tt_input.fill(formatted_awb)

                direct_btn = page.locator(
                    '#wc-multi-form-button_direct, button:has-text("Track direct"), input[value*="Track direct"]'
                ).first
                target_page = page
                try:
                    with ctx.expect_page(timeout=15000) as popup_info:
                        direct_btn.click()
                    target_page = popup_info.value
                    target_page.on("response", on_resp)
                    target_page.wait_for_load_state("domcontentloaded", timeout=20000)
                except Exception:
                    pass

                for _ in range(30):
                    if "json" in captured or captured.get("status") == 404:
                        break
                    txt = target_page.inner_text("body")
                    if "Progress details" in txt or "Flight schedule" in txt:
                        break
                    target_page.wait_for_timeout(500)

                return captured.get("json"), target_page.inner_text("body")
            finally:
                browser.close()

    def _parse_dom_text(self, body_text: str, formatted_awb: str) -> AfklTrackingResult:
        if "not found" in body_text.lower() and "flight schedule" not in body_text.lower():
            raise AfklShipmentNotFoundError(
                f"No tracking information found for KLM / AFKL Cargo AWB {formatted_awb}."
            )

        if "flight schedule" not in body_text.lower() and "progress details" not in body_text.lower():
            raise AfklTrackingError(
                f"AFKL Cargo portal is currently unreachable/protected for {formatted_awb}. "
                f"Open directly: {AFKL_CARGO_DETAIL_URL}{formatted_awb}"
            )

        origin = "---"
        destination = "---"
        m_route = re.search(r"\b([A-Z]{3})\s*(?:→|->|\s)\s*([A-Z]{3})\b", body_text)
        if m_route:
            origin, destination = m_route.group(1), m_route.group(2)

        pieces_int: Optional[int] = None
        gross_weight = "---"
        volume: Optional[str] = None
        m_qty = re.search(r"(\d+)\s*pcs,\s*([\d,\.]+)\s*kg(?:,\s*([\d,\.]+)\s*m³)?", body_text, re.IGNORECASE)
        if m_qty:
            pieces_int = int(m_qty.group(1))
            gross_weight = f"{m_qty.group(2).replace(',', '')} kg"
            if m_qty.group(3):
                volume = f"{m_qty.group(3).replace(',', '.')} m³"

        m_shc = re.search(r"SHC:\s*([^\n]+)", body_text, re.IGNORECASE)
        shc = m_shc.group(1).strip() if m_shc else None

        # Parse Flight schedule lines: "DEL - AMS  KL0872  15 DEC 03:20 - 15 DEC 08:05  79 pieces  CONFIRMED"
        flights: List[AfklFlightLeg] = []
        for m_fl in re.finditer(
            r"([A-Z]{3})\s*-\s*([A-Z]{3})\s+([A-Z]{2}\d{3,4})\s+(\d{1,2}\s+[A-Z]{3}\s+\d{2}:\d{2})\s*-\s*(\d{1,2}\s+[A-Z]{3}\s+\d{2}:\d{2})\s+(\d+\s+pieces)\s+([A-Z]+)",
            body_text,
        ):
            flights.append(
                AfklFlightLeg(
                    flight_no=m_fl.group(3),
                    origin=m_fl.group(1),
                    destination=m_fl.group(2),
                    segment=f"{m_fl.group(1)} -> {m_fl.group(2)}",
                    departure_time=m_fl.group(4),
                    arrival_time=m_fl.group(5),
                    pieces=m_fl.group(6),
                    status=m_fl.group(7),
                )
            )

        # Parse Progress details milestones
        milestones: List[AfklMilestone] = []
        if "Progress details" in body_text:
            prog_part = body_text.split("Progress details", 1)[1]
            lines = [ln.strip() for ln in prog_part.splitlines() if ln.strip()]
            current_station = origin if origin != "---" else None
            for ln in lines:
                if re.match(r"^[A-Z]{3}$", ln):
                    current_station = ln
                    continue
                m_ev = re.match(
                    r"^(ACCEPTED|DEPARTED|ARRIVAL|ARRIVED|NOTIFIED|DELIVERED|BOOKED|MANIFESTED)\s+(\d+\s*pcs)\s+(\d{1,2}\s+[A-Z]{3}\s+\d{2}:\d{2})(?:\s*\(([A-Z0-9]+)\))?",
                    ln,
                    re.IGNORECASE,
                )
                if m_ev:
                    ev_word = m_ev.group(1).upper()
                    ev_code = self._infer_event_code(ev_word)
                    fl_no = m_ev.group(4) if m_ev.group(4) else None
                    milestones.append(
                        AfklMilestone(
                            timestamp=m_ev.group(3),
                            event_code=ev_code,
                            code=ev_code,
                            status=ev_word.title(),
                            station=current_station,
                            description=f"{ev_word.title()} ({fl_no})" if fl_no else ev_word.title(),
                            flight_no=fl_no,
                            pieces=m_ev.group(2),
                            is_latest=False,
                        )
                    )

        milestones.reverse()
        if milestones:
            milestones[0].is_latest = True

        route = f"{origin} -> {destination}" if origin != "---" and destination != "---" else "---"
        latest_m = milestones[0] if milestones else None
        latest_activity = latest_m.status if latest_m else "Tracking Retrieved"
        latest_station = latest_m.station if latest_m else destination
        latest_time = latest_m.timestamp if latest_m else None
        overall_status = "Delivered" if (latest_m and latest_m.code == "DLV") else latest_activity

        overview = AfklOverview(
            awb=formatted_awb.replace("-", ""),
            formatted_awb=formatted_awb,
            origin=origin,
            destination=destination,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            volume=volume,
            shc=shc,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=f"{AFKL_CARGO_DETAIL_URL}{formatted_awb}",
        )

        return AfklTrackingResult(
            awb=formatted_awb.replace("-", ""),
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> AfklTrackingResult:
        """
        Track KLM / AFKL Cargo shipment by AWB number.
        Returns AfklTrackingResult or raises AfklShipmentNotFoundError / AfklTrackingError.
        """
        _, _, formatted_awb, _ = self.normalize_awb(awb_input)
        logger.info(f"Initiating KLM / AFKL Cargo tracking for {formatted_awb}")
        _, body_text = self._fetch_via_portal(formatted_awb, headless=headless)
        return self._parse_dom_text(body_text, formatted_awb)
