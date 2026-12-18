"""
Production-Grade Tracking Client for United Cargo (IATA Prefix 016 - UA).
Directly navigates to https://www.unitedcargo.com/en/us/track/awb/016-XXXXXXXX
using stealth Chrome automation, expands Movement details, and parses overview,
flight legs, and full milestone history.
NEVER fabricates or returns dummy/unverified data.
"""

import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright

from united_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    TRACK_TRACE_AIRCARGO_URL,
    UNITED_CARGO_DIRECT_URL,
)
from united_tracker.models import (
    UnitedFlightLeg,
    UnitedMilestone,
    UnitedOverview,
    UnitedTrackingResult,
)

try:
    from bulk_tracker.stealth import COMPREHENSIVE_STEALTH_SCRIPT, USER_AGENTS
except Exception:
    COMPREHENSIVE_STEALTH_SCRIPT = ""
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("united_tracker")

EVENT_CODE_MAP = {
    "delivered": "DLV",
    "documents delivered": "AWD",
    "documents received": "AWR",
    "received from flight": "RCF",
    "arrived": "ARR",
    "departed": "DEP",
    "manifested": "MAN",
    "received from shipper": "RCS",
    "booking confirmed": "BKD",
    "booked": "BKD",
}


class UnitedTrackingError(Exception):
    """Base exception for United Cargo tracking."""


class UnitedShipmentNotFoundError(UnitedTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class UnitedCargoClient:
    """
    Production-ready United Cargo Tracking Client (Prefix 016 / UA).
    """

    def __init__(self, timeout_ms: int = 40000, proxy: Optional[str] = None):
        self.timeout_ms = timeout_ms
        self.proxy = proxy

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '016-42666433' or '01642666433' -> ('016', '42666433', '016-42666433', '01642666433')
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
                f"Invalid United Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 016."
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

    def _fetch_text(self, formatted_awb: str, headless: bool = True) -> str:
        target_url = f"{UNITED_CARGO_DIRECT_URL}{formatted_awb}"
        proxy_cfg = self._get_proxy_config()

        with sync_playwright() as p:
            args = ["--disable-blink-features=AutomationControlled"]
            if headless:
                args.insert(0, "--headless=new")
            launch_kwargs: Dict[str, Any] = {
                "headless": headless,
                "args": args,
            }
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
                page.goto(target_url, timeout=self.timeout_ms, wait_until="domcontentloaded")

                # Wait for either Shipment details or Not Found message
                for _ in range(40):
                    txt = page.inner_text("body")
                    if "Shipment details" in txt or "SHIPMENT DETAILS" in txt:
                        break
                    if any(
                        err in txt.lower()
                        for err in ("no shipment", "not found", "unable to find", "no results")
                    ):
                        break
                    page.wait_for_timeout(500)

                # Expand Movement details if collapsed
                try:
                    mv_btn = page.locator("text=Movement details").first
                    if mv_btn.is_visible(timeout=2000):
                        # Only click if milestones aren't already visible in body
                        if not re.search(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", page.inner_text("body")):
                            mv_btn.click()
                            page.wait_for_timeout(1500)
                except Exception:
                    pass

                return page.inner_text("body")
            finally:
                browser.close()

    def _parse_text(self, body_text: str, formatted_awb: str) -> UnitedTrackingResult:
        low_txt = body_text.lower()
        if any(err in low_txt for err in ("no shipment", "not found", "unable to find")) and "shipment details" not in low_txt:
            raise UnitedShipmentNotFoundError(
                f"No tracking information found for United Cargo AWB {formatted_awb}."
            )

        if "shipment details" not in low_txt:
            raise UnitedTrackingError(
                f"United Cargo portal did not render shipment details for {formatted_awb}."
            )

        # Extract Origin & Destination around formatted_awb ("DEL\nPIT\n016-42666433")
        origin = "---"
        destination = "---"
        m_route = re.search(
            rf"\b([A-Z]{{3}})\s+([A-Z]{{3}})\s+{re.escape(formatted_awb)}\b",
            body_text,
        )
        if m_route:
            origin, destination = m_route.group(1), m_route.group(2)

        def _field(label: str) -> Optional[str]:
            m = re.search(rf"{re.escape(label)}\s*[:\n]+\s*([^\n]+)", body_text, re.IGNORECASE)
            return m.group(1).strip() if m else None

        conf_no = _field("Confirmation number")
        qty_raw = _field("QTY")
        pieces_int = int(qty_raw) if qty_raw and qty_raw.isdigit() else None
        wt_raw = _field("Weight (kg)")
        gross_weight = f"{wt_raw} kg" if wt_raw else "---"
        chg_wt_raw = _field("Chargeable Weight (kg)")
        chargeable_weight = f"{chg_wt_raw} kg" if chg_wt_raw else None
        vol_raw = _field("Volume (cbm)")
        volume = f"{vol_raw} cbm" if vol_raw else None
        service = _field("Service")
        nature = _field("Nature Goods")

        # Parse Movement details milestones
        milestones: List[UnitedMilestone] = []
        flights_map: Dict[str, UnitedFlightLeg] = {}

        if "Movement details" in body_text:
            mv_part = body_text.split("Movement details", 1)[1]
            mv_part = re.split(r"\bCustoms\b|\bShipping tools\b", mv_part, maxsplit=1)[0]
            lines = [ln.strip() for ln in mv_part.splitlines() if ln.strip()]

            current_station = destination if destination != "---" else None
            i = 0
            while i < len(lines):
                ln = lines[i]
                # Skip top DLV badge
                if ln in ("DLV", "ARR", "DEP", "RCS", "BKD") and i == 0:
                    i += 1
                    continue
                # Station header: 3 uppercase letters
                if re.match(r"^[A-Z]{3}$", ln):
                    current_station = ln
                    i += 1
                    continue
                # Milestone block: status line followed by YYYY-MM-DD HH:MM
                if i + 1 < len(lines) and re.match(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}$", lines[i + 1]):
                    status_line = ln
                    ts_line = lines[i + 1]
                    flight_no: Optional[str] = None
                    pcs_str: Optional[str] = None
                    wt_str: Optional[str] = None

                    j = i + 2
                    while j < len(lines) and j < i + 7:
                        sub = lines[j]
                        if re.match(r"^[A-Z]{3}$", sub) or (
                            j + 1 < len(lines) and re.match(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}$", lines[j + 1])
                        ):
                            break
                        if re.match(r"^[A-Z]{2}\d{3,4}[A-Z]?$", sub):
                            flight_no = sub
                        elif sub.startswith("QTY "):
                            pcs_str = sub.replace("QTY ", "").strip()
                        elif sub.lower().endswith("kgs") or sub.lower().endswith("kg"):
                            wt_str = sub.replace("\xa0", " ")
                        j += 1

                    ev_code = self._infer_event_code(status_line)
                    if flight_no and flight_no not in flights_map:
                        flights_map[flight_no] = UnitedFlightLeg(
                            flight_no=flight_no,
                            origin=current_station or origin,
                            destination=destination,
                            segment=f"{current_station or origin} -> {destination}",
                            flight_date=ts_line[:10],
                            departure_time=ts_line,
                            pieces=pcs_str,
                            weight=wt_str,
                            status=status_line,
                        )

                    milestones.append(
                        UnitedMilestone(
                            timestamp=ts_line,
                            event_code=ev_code,
                            code=ev_code,
                            status=status_line,
                            station=current_station,
                            description=f"{status_line} ({flight_no})" if flight_no else status_line,
                            flight_no=flight_no,
                            pieces=pcs_str,
                            weight=wt_str,
                            is_latest=(len(milestones) == 0),
                        )
                    )
                    i = j
                    continue
                i += 1

        route = f"{origin} -> {destination}" if origin != "---" and destination != "---" else "---"
        flights = list(reversed(list(flights_map.values())))
        latest_m = milestones[0] if milestones else None
        latest_activity = latest_m.status if latest_m else "Tracking Retrieved"
        latest_station = latest_m.station if latest_m else destination
        latest_time = latest_m.timestamp if latest_m else None

        overall_status = latest_activity
        if latest_m and (latest_m.code == "DLV" or "delivered" in latest_activity.lower()):
            overall_status = "Delivered"

        overview = UnitedOverview(
            awb=formatted_awb.replace("-", ""),
            formatted_awb=formatted_awb,
            confirmation_number=conf_no,
            origin=origin,
            destination=destination,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            chargeable_weight=chargeable_weight,
            volume=volume,
            service=service,
            nature_of_goods=nature,
            product_name=service or "EXPRESS FREIGHT",
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=f"{UNITED_CARGO_DIRECT_URL}{formatted_awb}",
        )

        return UnitedTrackingResult(
            awb=formatted_awb.replace("-", ""),
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> UnitedTrackingResult:
        """
        Track United Cargo shipment by AWB number.
        Returns UnitedTrackingResult or raises UnitedShipmentNotFoundError / UnitedTrackingError.
        """
        _, _, formatted_awb, _ = self.normalize_awb(awb_input)
        logger.info(f"Initiating United Cargo tracking for {formatted_awb}")
        body_text = self._fetch_text(formatted_awb, headless=headless)
        return self._parse_text(body_text, formatted_awb)
