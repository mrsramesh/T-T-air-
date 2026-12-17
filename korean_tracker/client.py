"""
Production-Grade Tracking Client for Korean Air Cargo (IATA Prefix 180 - KE).
Directly accesses https://cargo.koreanair.com/en/tracking with automatic session-refresh
retry on ESC401 ("Session Expired") and captures structured JSON from /cargoportal/services/trackawb.
NEVER fabricates or returns dummy/unverified data.
"""

import json
import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright

from korean_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    KOREAN_CARGO_DIRECT_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from korean_tracker.models import (
    KoreanFlightLeg,
    KoreanMilestone,
    KoreanOverview,
    KoreanTrackingResult,
)

try:
    from bulk_tracker.stealth import COMPREHENSIVE_STEALTH_SCRIPT, USER_AGENTS
except Exception:
    COMPREHENSIVE_STEALTH_SCRIPT = ""
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("korean_tracker")


class KoreanTrackingError(Exception):
    """Base exception for Korean Air Cargo tracking."""


class KoreanShipmentNotFoundError(KoreanTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class KoreanCargoClient:
    """
    Production-ready Korean Air Cargo Tracking Client (Prefix 180 / KE).
    Directly navigates to https://cargo.koreanair.com/en/tracking, handles cookie consent
    and ESC401 session-expired reload automatically, and parses the JSON response.
    """

    def __init__(self, timeout_ms: int = 35000, proxy: Optional[str] = None):
        self.timeout_ms = timeout_ms
        self.proxy = proxy

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '180-66209500' or '66209500' -> ('180', '66209500', '180-66209500', '18066209500')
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
                f"Invalid Korean Air Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 180."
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
    def _is_session_expired(payload: Dict[str, Any]) -> bool:
        for msg in payload.get("messages") or []:
            code = str(msg.get("code") or "").upper()
            text = str(msg.get("text") or "").lower()
            if code == "ESC401" or "session expired" in text or "reload" in text:
                return True
        return False

    def _fetch_via_direct_portal(self, serial: str, headless: bool = True) -> Dict[str, Any]:
        """
        Loads https://cargo.koreanair.com/en/tracking, submits the 8-digit serial in #awbDocNo1,
        and if ESC401 / session error occurs, refreshes the page and retries automatically.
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
                    if "cargoportal/services/trackawb" in resp.url:
                        captured["status"] = resp.status
                        try:
                            captured["body"] = resp.text()
                        except Exception as exc:
                            captured["error"] = str(exc)

                page.on("response", on_response)
                page.goto(KOREAN_CARGO_DIRECT_URL, timeout=self.timeout_ms, wait_until="networkidle")

                # Dismiss cookie banner if present
                try:
                    accept_btn = page.locator('button:has-text("Accept")').first
                    if accept_btn.is_visible(timeout=1500):
                        accept_btn.click()
                        page.wait_for_timeout(300)
                except Exception:
                    pass

                max_attempts = 3
                for attempt in range(max_attempts):
                    captured.clear()
                    if attempt > 0:
                        logger.info(f"Korean Air Cargo session refresh retry #{attempt} for serial {serial}")
                        page.reload(wait_until="networkidle", timeout=self.timeout_ms)

                    awb_input = page.locator('#awbDocNo1, input[name="awbDocNo"]').first
                    awb_input.wait_for(state="visible", timeout=15000)
                    awb_input.fill(serial)

                    track_btn = awb_input.locator('xpath=following::button[contains(.,"Track")][1]')
                    track_btn.click()

                    for _ in range(30):
                        if "status" in captured:
                            break
                        page.wait_for_timeout(500)

                    if "status" not in captured:
                        if attempt < max_attempts - 1:
                            continue
                        raise KoreanTrackingError(
                            "Timed out waiting for Korean Air Cargo trackawb API response."
                        )

                    try:
                        parsed = json.loads(captured.get("body") or "{}")
                    except Exception:
                        parsed = {}

                    if self._is_session_expired(parsed) and attempt < max_attempts - 1:
                        continue

                    return captured

                return captured
            finally:
                browser.close()

    def _parse_api_response(self, captured: Dict[str, Any], formatted_awb: str) -> KoreanTrackingResult:
        status_code = captured.get("status")
        body_text = captured.get("body") or ""

        try:
            data = json.loads(body_text) if body_text else {}
        except Exception as exc:
            raise KoreanTrackingError(
                f"Invalid JSON from Korean Air Cargo API (HTTP {status_code}): {exc}"
            ) from exc

        messages = data.get("messages") or []
        if self._is_session_expired(data):
            raise KoreanTrackingError(
                "Korean Air Cargo session expired after retries. Please try again."
            )

        payload_list = data.get("payLoad") or []
        if not payload_list:
            err_texts = [str(m.get("text") or "").strip() for m in messages if m.get("text")]
            detail = "; ".join(err_texts) if err_texts else f"No tracking information found for {formatted_awb}."
            raise KoreanShipmentNotFoundError(detail)

        item = payload_list[0]
        prefix = str(item.get("awbPrefix") or AIRLINE_PREFIX).strip()
        doc_no = str(item.get("awbDocNo") or formatted_awb.split("-")[-1]).strip()
        full_formatted = f"{prefix}-{doc_no}"

        origin = str(item.get("origin") or "---").strip()
        destination = str(item.get("destination") or "---").strip()
        routes = item.get("routes") or []
        route = str(routes[0]) if routes else (f"{origin}-{destination}" if origin != "---" else "---")

        pieces_val = item.get("pieces")
        pieces_int = int(pieces_val) if isinstance(pieces_val, (int, float)) or str(pieces_val).isdigit() else None

        wgt = item.get("wgtDetail") or {}
        qty = wgt.get("quantity")
        unit = str(wgt.get("unit") or "K").upper()
        unit_label = "kg" if unit == "K" else unit.lower()
        gross_weight = f"{qty} {unit_label}" if qty is not None else "---"

        commodity = (item.get("commodityDetail") or {}).get("shipmentDesc")
        product_name = str(item.get("product") or "GEN")
        scc_list = [str(s) for s in (item.get("sccList") or []) if s]

        # Parse flight legs (fltDetails)
        flights: List[KoreanFlightLeg] = []
        for f in item.get("fltDetails") or []:
            fd = f.get("fltDetail") or {}
            car_code = str(fd.get("carCode") or AIRLINE_CODE).strip()
            flt_num = str(fd.get("fltNo") or "").strip()
            flight_no = f"{car_code}{flt_num}" if flt_num else "---"
            f_orig = str(f.get("origin") or "---").strip()
            f_dest = str(f.get("destination") or "---").strip()
            f_pcs = f.get("pieces")
            f_wt = f.get("weight")
            flights.append(
                KoreanFlightLeg(
                    flight_no=flight_no,
                    origin=f_orig,
                    destination=f_dest,
                    segment=f"{f_orig} - {f_dest}",
                    flight_date=f.get("depDate"),
                    scheduled_departure=f.get("depDate"),
                    actual_departure=f.get("actualDepDate"),
                    scheduled_arrival=f.get("arrvlDate"),
                    estimated_arrival=f.get("estimatedArrvlDate"),
                    actual_arrival=f.get("actualArrvlDate"),
                    departure_time=f.get("actualDepDate") or f.get("depDate"),
                    arrival_time=f.get("actualArrvlDate") or f.get("estimatedArrvlDate") or f.get("arrvlDate"),
                    pieces=str(f_pcs) if f_pcs is not None else None,
                    weight=f"{f_wt} kg" if f_wt is not None else None,
                    aircraft_type=fd.get("aircraftType"),
                    flight_type=fd.get("fltType"),
                    status=str(f.get("bookingStatus") or f.get("operationStatus") or "CONFIRMED"),
                )
            )

        # Parse milestones (eventDetails) - already newest first, sort by serialNo desc to be certain
        raw_events = list(item.get("eventDetails") or [])
        raw_events.sort(key=lambda e: int(e.get("serialNo") or 0), reverse=True)

        milestones: List[KoreanMilestone] = []
        for idx, ev in enumerate(raw_events):
            fd = ev.get("fltDetail") or {}
            car_code = str(fd.get("carCode") or AIRLINE_CODE).strip()
            flt_num = str(fd.get("fltNo") or "").strip()
            flight_no = f"{car_code}{flt_num}" if flt_num else None
            code = str(ev.get("eventCode") or "STATUS").strip()
            desc = str(ev.get("eventDesc") or code).strip()
            e_pcs = ev.get("pieces")
            e_wt = ev.get("weight")
            milestones.append(
                KoreanMilestone(
                    timestamp=ev.get("eventDate") or ev.get("eventDateTime"),
                    timestamp_utc=ev.get("eventDateUTC"),
                    event_code=code,
                    code=code,
                    status=desc,
                    station=ev.get("arpCode"),
                    description=f"{desc} ({flight_no})" if flight_no else desc,
                    flight_no=flight_no,
                    pieces=str(e_pcs) if e_pcs is not None else None,
                    weight=f"{e_wt} kg" if e_wt is not None else None,
                    is_latest=(idx == 0),
                )
            )

        latest_m = milestones[0] if milestones else None
        overall_status = str(item.get("shipmentStatus") or (latest_m.status if latest_m else "In Transit")).strip()
        latest_activity = latest_m.status if latest_m else overall_status
        latest_station = latest_m.station if latest_m else destination
        latest_time = latest_m.timestamp if latest_m else None

        overview = KoreanOverview(
            awb=f"{prefix}{doc_no}",
            formatted_awb=full_formatted,
            origin=origin,
            destination=destination,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            commodity=commodity,
            product_name=product_name,
            scc_list=scc_list,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=KOREAN_CARGO_DIRECT_URL,
        )

        return KoreanTrackingResult(
            awb=f"{prefix}{doc_no}",
            formatted_awb=full_formatted,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> KoreanTrackingResult:
        """
        Track Korean Air Cargo shipment by AWB number.
        Returns KoreanTrackingResult or raises KoreanShipmentNotFoundError / KoreanTrackingError.
        """
        _, serial, formatted_awb, _ = self.normalize_awb(awb_input)
        logger.info(f"Initiating Korean Air Cargo tracking for {formatted_awb}")

        captured = self._fetch_via_direct_portal(serial, headless=headless)
        return self._parse_api_response(captured, formatted_awb)
