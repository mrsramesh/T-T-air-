"""
Production-Grade Tracking Client for LOT Polish Airlines Cargo (IATA Prefix 080 - LO).
Retrieves live shipment routing, flight/truck legs, and milestone history from LOT Cargo
(direct portal & Track-Trace integration) using stealth browser automation and structured API capture.
NEVER fabricates or returns dummy/unverified data.
"""

import json
import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright

from lot_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    LOT_CARGO_API_URL,
    LOT_CARGO_DIRECT_URL,
    LOT_STATUS_DESCRIPTIONS,
    TRACK_TRACE_AIRCARGO_URL,
)
from lot_tracker.models import (
    LotFlightLeg,
    LotMilestone,
    LotOverview,
    LotTrackingResult,
)

try:
    from bulk_tracker.stealth import COMPREHENSIVE_STEALTH_SCRIPT, USER_AGENTS
except Exception:
    COMPREHENSIVE_STEALTH_SCRIPT = ""
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("lot_tracker")


class LotTrackingError(Exception):
    """Base exception for LOT Cargo tracking."""


class LotShipmentNotFoundError(LotTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class LotCargoClient:
    """
    Production-ready LOT Polish Airlines Cargo Tracking Client (Prefix 080 / LO).
    1. Primary: Direct LOT Cargo portal (https://cargo-tracking.lot.com/) with API JSON capture.
    2. Fallback: Track-Trace (https://www.track-trace.com/aircargo) -> Track direct -> LOT iframe.
    """

    def __init__(self, timeout_ms: int = 35000, proxy: Optional[str] = None):
        self.timeout_ms = timeout_ms
        self.proxy = proxy

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '080-39334374' or '39334374' -> ('080', '39334374', '080-39334374', '08039334374')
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
                f"Invalid LOT Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 080."
            )

        formatted = f"{prefix}-{serial}"
        full_digits = f"{prefix}{serial}"
        return prefix, serial, formatted, full_digits

    @staticmethod
    def _text(node: Any) -> str:
        if isinstance(node, dict):
            return str(node.get("_text") or "").strip()
        if node is None:
            return ""
        return str(node).strip()

    @staticmethod
    def _as_list(node: Any) -> List[Dict[str, Any]]:
        if isinstance(node, list):
            return [x for x in node if isinstance(x, dict)]
        if isinstance(node, dict):
            return [node]
        return []

    def _get_proxy_config(self) -> Optional[Dict[str, str]]:
        if self.proxy:
            return {"server": self.proxy}
        try:
            from bulk_tracker.proxy_pool import get_playwright_proxy
            return get_playwright_proxy()
        except Exception:
            return None

    def _fetch_via_direct_portal(self, serial: str, headless: bool = True) -> Dict[str, Any]:
        """
        Loads https://cargo-tracking.lot.com/, submits the 8-digit serial,
        and captures the JSON response from api.lot.com/cargo/parcel/search.
        """
        captured: Dict[str, Any] = {}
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

                def on_response(resp):
                    if "api.lot.com/cargo/parcel/search" in resp.url:
                        captured["status"] = resp.status
                        try:
                            captured["body"] = resp.text()
                        except Exception as exc:
                            captured["error"] = str(exc)

                page.on("response", on_response)
                page.goto(LOT_CARGO_DIRECT_URL, timeout=self.timeout_ms, wait_until="domcontentloaded")

                input_loc = page.locator(
                    'input[placeholder*="Enter tracking number"], input[formcontrolname], input[type="text"]'
                ).first
                input_loc.wait_for(state="visible", timeout=15000)
                input_loc.fill(serial)

                search_btn = page.locator('button:has-text("Search")').first
                search_btn.click()

                # Wait up to 15s for the API response to arrive
                deadline_iters = 30
                for _ in range(deadline_iters):
                    if "status" in captured:
                        break
                    page.wait_for_timeout(500)

                if "status" not in captured:
                    raise LotTrackingError(
                        "Timed out waiting for LOT Cargo tracking API response on direct portal."
                    )

                return captured
            finally:
                browser.close()

    def _fetch_via_track_trace(self, formatted_awb: str, serial: str, headless: bool = True) -> Dict[str, Any]:
        """
        Fallback: Navigates to https://www.track-trace.com/aircargo, enters the full AWB,
        clicks 'Track direct', locates the LOT Cargo iframe, submits the serial,
        and captures the JSON response from api.lot.com/cargo/parcel/search.
        """
        captured: Dict[str, Any] = {}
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

                target_page = page
                try:
                    with ctx.expect_page(timeout=12000) as popup_info:
                        direct_btn.click()
                    target_page = popup_info.value
                except Exception:
                    pass

                def on_response(resp):
                    if "api.lot.com/cargo/parcel/search" in resp.url:
                        captured["status"] = resp.status
                        try:
                            captured["body"] = resp.text()
                        except Exception as exc:
                            captured["error"] = str(exc)

                target_page.on("response", on_response)
                target_page.wait_for_load_state("domcontentloaded", timeout=20000)

                # Wait for LOT Cargo iframe to appear
                lot_frame = None
                for _ in range(25):
                    for frame in target_page.frames:
                        if "cargo-tracking.lot.com" in (frame.url or ""):
                            lot_frame = frame
                            break
                    if lot_frame:
                        break
                    target_page.wait_for_timeout(500)

                if not lot_frame:
                    raise LotTrackingError("LOT Cargo iframe did not load inside Track-Trace.")

                frame_input = lot_frame.locator('input[placeholder*="Enter tracking number"]').first
                frame_input.wait_for(state="visible", timeout=15000)
                frame_input.fill(serial)

                lot_frame.locator('button:has-text("Search")').first.click()

                for _ in range(30):
                    if "status" in captured:
                        break
                    target_page.wait_for_timeout(500)

                if "status" not in captured:
                    raise LotTrackingError(
                        "Timed out waiting for LOT Cargo API response via Track-Trace."
                    )

                return captured
            finally:
                browser.close()

    def _parse_api_response(self, captured: Dict[str, Any], formatted_awb: str) -> LotTrackingResult:
        status_code = captured.get("status")
        body_text = captured.get("body") or ""

        try:
            payload = json.loads(body_text) if body_text else {}
        except Exception as exc:
            raise LotTrackingError(f"Invalid JSON from LOT Cargo API (HTTP {status_code}): {exc}") from exc

        awb_node = payload.get("Cargo", {}).get("Awb", {})
        err_msg = self._text(awb_node.get("ErrorMessage"))

        if status_code == 404 or err_msg:
            raise LotShipmentNotFoundError(
                err_msg or f"No tracking information found for LOT Cargo AWB {formatted_awb}."
            )

        if status_code and status_code >= 400:
            raise LotTrackingError(
                f"LOT Cargo API returned HTTP {status_code} for {formatted_awb}."
            )

        if not awb_node:
            raise LotShipmentNotFoundError(
                f"Empty tracking response for LOT Cargo AWB {formatted_awb}."
            )

        awb_num = (awb_node.get("_attributes") or {}).get("num") or formatted_awb
        origin = self._text(awb_node.get("AwbOrigin")) or "---"
        destination = self._text(awb_node.get("AwbDestination")) or "---"
        route = f"{origin} -> {destination}" if origin != "---" and destination != "---" else "---"

        pieces_raw = self._text(awb_node.get("AwbPieces"))
        pieces_int = int(pieces_raw) if pieces_raw.isdigit() else None

        weight_raw = self._text(awb_node.get("AwbWeight"))
        gross_weight = f"{weight_raw} kg" if weight_raw else "---"

        vol_raw = self._text(awb_node.get("AwbVolume"))
        volume = f"{vol_raw} m³" if vol_raw else None

        # Parse Routing (Booking / Flight & Truck legs)
        routing_lines = self._as_list((awb_node.get("Routing") or {}).get("line"))
        flights: List[LotFlightLeg] = []
        for line in routing_lines:
            f_orig = self._text(line.get("FlightOrigin")) or "---"
            f_dest = self._text(line.get("FlightDest")) or "---"
            f_num = self._text(line.get("FlightNum")) or "---"
            f_date = self._text(line.get("FlightDate")) or None
            f_pcs = self._text(line.get("Pieces")) or None
            f_wt = self._text(line.get("Weight"))
            f_vol = self._text(line.get("Volume")) or None
            f_cat = self._text(line.get("FlightCat")).upper()
            f_alloc = self._text(line.get("Alloc")) or None
            f_status = self._text(line.get("Status")) or f_alloc or "Confirmed"

            flights.append(
                LotFlightLeg(
                    flight_no=f_num,
                    origin=f_orig,
                    destination=f_dest,
                    segment=f"{f_orig} -> {f_dest}",
                    flight_date=f_date,
                    departure_time=f_date,
                    pieces=f_pcs,
                    weight=f"{f_wt} kg" if f_wt else None,
                    volume=f_vol,
                    transport_mode="Truck" if f_cat == "T" else "Air",
                    alloc=f_alloc,
                    status=LOT_STATUS_DESCRIPTIONS.get(f_status, f_status),
                )
            )

        # Parse Segments (Milestones / Status History)
        segments = self._as_list((awb_node.get("Segments") or {}).get("Segment"))
        # Sort newest first using sequence attribute
        segments.sort(
            key=lambda s: int((s.get("_attributes") or {}).get("sequence") or 0),
            reverse=True,
        )

        milestones: List[LotMilestone] = []
        for idx, seg in enumerate(segments):
            code = self._text(seg.get("StatusCode")) or "STATUS"
            raw_status = self._text(seg.get("Status"))
            desc = raw_status or LOT_STATUS_DESCRIPTIONS.get(code, code)

            s_orig = self._text(seg.get("Origin"))
            s_dest = self._text(seg.get("Dest"))
            # Arrival/receipt events occur at Dest; departure/origin/notification events at Origin or Dest
            if code in ("ARR", "RCF", "DLV", "AWR", "AWD", "NFD") and s_dest:
                station = s_dest if code in ("ARR", "RCF", "DLV") else (s_orig or s_dest)
            else:
                station = s_orig or s_dest or None

            ev_date = self._text(seg.get("EventDate"))
            ev_time = self._text(seg.get("EventTime"))
            timestamp = f"{ev_date} {ev_time}".strip() if (ev_date or ev_time) else None

            fl_num = self._text(seg.get("FlightNum")) or None
            s_pcs = self._text(seg.get("NumPieces")) or None
            s_wt = self._text(seg.get("Weight"))

            milestones.append(
                LotMilestone(
                    timestamp=timestamp,
                    date=ev_date or None,
                    time=ev_time or None,
                    event_code=code,
                    code=code,
                    status=desc,
                    station=station,
                    description=desc,
                    details=f"Flight {fl_num}" if fl_num else None,
                    flight_no=fl_num,
                    pieces=s_pcs,
                    weight=f"{s_wt} kg" if s_wt else None,
                    is_latest=(idx == 0),
                )
            )

        latest_m = milestones[0] if milestones else None
        latest_code = (latest_m.code or "") if latest_m else ""
        latest_activity = latest_m.status if latest_m else "Tracking Retrieved"
        latest_station = latest_m.station if latest_m else destination
        latest_time = latest_m.timestamp if latest_m else None

        overall_status = "In Transit"
        if latest_code == "DLV" or "delivered to consignee" in latest_activity.lower():
            overall_status = "Delivered"
        elif latest_code in ("NFD", "AWD", "RCF", "ARR"):
            overall_status = latest_activity
        elif latest_code == "DEP":
            overall_status = "Departed"
        elif latest_code in ("BKD", "RCS", "FOH", "MAN", "PRE"):
            overall_status = latest_activity

        overview = LotOverview(
            awb=awb_num.replace("-", ""),
            formatted_awb=awb_num,
            origin=origin,
            destination=destination,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            volume=volume,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=LOT_CARGO_DIRECT_URL,
        )

        return LotTrackingResult(
            awb=awb_num.replace("-", ""),
            formatted_awb=awb_num,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> LotTrackingResult:
        """
        Track LOT Polish Airlines Cargo shipment by AWB number.
        Returns LotTrackingResult or raises LotShipmentNotFoundError / LotTrackingError.
        """
        _, serial, formatted_awb, _ = self.normalize_awb(awb_input)
        logger.info(f"Initiating LOT Cargo tracking for {formatted_awb}")

        try:
            captured = self._fetch_via_direct_portal(serial, headless=headless)
            return self._parse_api_response(captured, formatted_awb)
        except LotShipmentNotFoundError:
            raise
        except Exception as primary_err:
            logger.warning(
                f"Direct LOT Cargo portal failed for {formatted_awb} ({primary_err}); trying Track-Trace fallback."
            )
            try:
                captured = self._fetch_via_track_trace(formatted_awb, serial, headless=headless)
                return self._parse_api_response(captured, formatted_awb)
            except LotShipmentNotFoundError:
                raise
            except Exception as fallback_err:
                raise LotTrackingError(
                    f"LOT Cargo tracking failed for {formatted_awb}: {fallback_err}"
                ) from fallback_err
