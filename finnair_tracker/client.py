"""
Production-Grade Tracking Client for Finnair Cargo (IATA Prefix 105 - AY).
Navigates to https://cargo.finnair.com/api/offerandorder/#/shipments/list?type=D&values=<11digits>,
skips any cancelled order cards ("Your order is cancelled"), clicks Tracking Details on the
valid active shipment, and captures the structured Accelya Offer & Order JSON response.
Supports up to 3-minute wait for slow portal responses.
NEVER fabricates or returns dummy/unverified data.
"""

import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright

from finnair_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    FINNAIR_CARGO_LIST_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from finnair_tracker.models import (
    FinnairFlightLeg,
    FinnairMilestone,
    FinnairOverview,
    FinnairTrackingResult,
)

try:
    from bulk_tracker.stealth import COMPREHENSIVE_STEALTH_SCRIPT, USER_AGENTS
except Exception:
    COMPREHENSIVE_STEALTH_SCRIPT = ""
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("finnair_tracker")


class FinnairTrackingError(Exception):
    """Base exception for Finnair Cargo tracking."""


class FinnairShipmentNotFoundError(FinnairTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class FinnairCargoClient:
    """
    Production-ready Finnair Cargo Tracking Client (Prefix 105 / AY).
    Uses a generous 180s (3 min) timeout to accommodate slow Accelya portal responses.
    """

    def __init__(self, timeout_ms: int = 180000, proxy: Optional[str] = None):
        self.timeout_ms = timeout_ms
        self.proxy = proxy

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '105-91453460' or '10591453460' -> ('105', '91453460', '105-91453460', '10591453460')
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
                f"Invalid Finnair Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 105."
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

    def _fetch_order_via_portal(self, full_digits: str, headless: bool = True) -> Dict[str, Any]:
        target_url = f"{FINNAIR_CARGO_LIST_URL}{full_digits}"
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

                def on_resp(resp):
                    url = resp.url
                    if "/api/order/services/cargo/v1/orders/actions/search" in url:
                        try:
                            captured["search"] = resp.json()
                        except Exception:
                            pass
                    elif "/api/order/services/cargo/v1/orders/b" in url:
                        try:
                            captured["order"] = resp.json()
                        except Exception:
                            pass

                page.on("response", on_resp)
                page.goto(target_url, timeout=self.timeout_ms, wait_until="domcontentloaded")

                # Wait up to timeout_ms (3 minutes) for either Tracking Details button or empty search results
                max_polls = max(20, int(self.timeout_ms / 1000))
                found_btns = False
                for _ in range(max_polls):
                    if page.locator('button:has-text("Tracking Details")').count() > 0:
                        found_btns = True
                        break
                    body_txt = page.inner_text("body")
                    if "No records found" in body_txt or "Search Results (0)" in body_txt:
                        raise FinnairShipmentNotFoundError(
                            f"No tracking records found for Finnair Cargo AWB {full_digits}."
                        )
                    page.wait_for_timeout(1000)

                if not found_btns:
                    raise FinnairTrackingError(
                        f"Timed out waiting for Finnair Cargo search results for {full_digits}."
                    )

                # Click Tracking Details on the valid (non-cancelled) order card
                btns = page.locator('button:has-text("Tracking Details")')
                clicked = False
                for i in range(btns.count()):
                    card = btns.nth(i).locator('xpath=ancestor::div[contains(.,"JRN No.")][1]')
                    card_txt = (card.inner_text() if card.count() else "").lower()
                    if "cancelled" not in card_txt and "canceled" not in card_txt:
                        btns.nth(i).click()
                        clicked = True
                        break
                if not clicked:
                    btns.first.click()

                # Wait for /orders/b... JSON response (up to 60s)
                for _ in range(120):
                    if "order" in captured:
                        break
                    page.wait_for_timeout(500)

                if "order" not in captured:
                    raise FinnairTrackingError(
                        f"Timed out waiting for Finnair Cargo order details for {full_digits}."
                    )

                return captured["order"]
            finally:
                browser.close()

    def _parse_order_json(
        self, order_json: Dict[str, Any], formatted_awb: str, full_digits: str
    ) -> FinnairTrackingResult:
        data = order_json.get("data") or {}
        items = (data.get("orderItems") or {}).get("orderItem") or []
        if not items:
            raise FinnairShipmentNotFoundError(
                f"No order details found for Finnair Cargo AWB {formatted_awb}."
            )

        oi = items[0]
        ac = (oi.get("productInfo") or {}).get("airCapacity") or {}
        orig_obj = ac.get("origin") or {}
        dest_obj = ac.get("destination") or {}
        origin = str(orig_obj.get("code") or "---").strip()
        origin_name = orig_obj.get("name")
        destination = str(dest_obj.get("code") or "---").strip()
        destination_name = dest_obj.get("name")
        route = f"{origin} -> {destination}" if origin != "---" and destination != "---" else "---"

        cargo_info = ac.get("cargoInfo") or {}
        q_list = cargo_info.get("quantityInfo") or []
        q0 = q_list[0] if q_list else {}
        pcs_val = q0.get("piece")
        pieces_int = int(pcs_val) if pcs_val is not None else None

        wt_obj = q0.get("weight") or {}
        wt_val = wt_obj.get("value")
        wt_unit = str((wt_obj.get("unit") or {}).get("code") or "K").upper()
        gross_weight = f"{wt_val} {'KG' if wt_unit == 'K' else wt_unit}" if wt_val is not None else "---"

        vol_obj = q0.get("volume") or {}
        vol_val = vol_obj.get("value")
        volume = f"{round(float(vol_val), 3)} CBM" if vol_val is not None else None

        commodity = (cargo_info.get("commodityCode") or {}).get("description")
        product_name = str((ac.get("product") or {}).get("name") or "General Cargo")
        jrn_no = str((oi.get("reference") or {}).get("jobReferenceNumber") or "").strip() or None

        # Parse milestones from fulfillmentInfo.serviceInfo.milestone
        raw_milestones = (
            ((oi.get("fulfillmentInfo") or {}).get("serviceInfo") or {}).get("milestone") or []
        )
        milestones: List[FinnairMilestone] = []
        flights_map: Dict[str, FinnairFlightLeg] = {}

        for idx, m in enumerate(raw_milestones):
            code_obj = m.get("code") or {}
            ev_code = str(code_obj.get("code") or "STATUS").strip()
            ev_desc = str(code_obj.get("description") or ev_code).strip()
            import_msg = m.get("importStatusMessage")
            station = str((m.get("station") or {}).get("code") or "").strip() or None
            ts = (m.get("statusDate") or {}).get("achieved")

            s_qty = (m.get("statusData") or {}).get("quantity") or {}
            s_pcs = s_qty.get("piece")
            s_wt_obj = s_qty.get("weight") or {}
            s_wt = s_wt_obj.get("value")
            s_wt_unit = str((s_wt_obj.get("unit") or {}).get("code") or "K")

            # Extract flight number if present in description or import message
            combined_txt = f"{ev_desc} {import_msg or ''}"
            fl_match = re.search(r"\b([A-Z]{2})-?(\d{3,4})\b", combined_txt)
            flight_no = f"{fl_match.group(1)}{fl_match.group(2)}" if fl_match else None

            # Extract flight leg if segment like DEL-HEL or HEL-ARN appears
            seg_match = re.search(r"\b([A-Z]{3})-([A-Z]{3})\b", combined_txt)
            if flight_no and flight_no not in flights_map:
                f_orig = seg_match.group(1) if seg_match else (station or origin)
                f_dest = seg_match.group(2) if seg_match else destination
                flights_map[flight_no] = FinnairFlightLeg(
                    flight_no=flight_no,
                    origin=f_orig,
                    destination=f_dest,
                    segment=f"{f_orig} -> {f_dest}",
                    flight_date=ts[:10] if ts else None,
                    departure_time=ts,
                    status="Completed" if ev_code in ("ARR", "RCF", "DLV") else "Departed",
                )

            milestones.append(
                FinnairMilestone(
                    timestamp=ts,
                    event_code=ev_code,
                    code=ev_code,
                    status=ev_desc,
                    station=station,
                    description=import_msg or ev_desc,
                    flight_no=flight_no,
                    pieces=str(s_pcs) if s_pcs is not None else None,
                    weight=f"{s_wt} {s_wt_unit}" if s_wt is not None else None,
                    is_latest=bool(m.get("latestMilestone")) or (idx == 0),
                )
            )

        flights = list(reversed(list(flights_map.values())))
        latest_m = milestones[0] if milestones else None
        latest_activity = latest_m.status if latest_m else "Tracking Retrieved"
        latest_station = latest_m.station if latest_m else destination
        latest_time = latest_m.timestamp if latest_m else None

        overall_status = latest_activity
        if latest_m and (latest_m.code == "DLV" or "delivered" in latest_activity.lower()):
            overall_status = "Delivered"

        overview = FinnairOverview(
            awb=full_digits,
            formatted_awb=formatted_awb,
            jrn_no=jrn_no,
            origin=origin,
            origin_name=origin_name,
            destination=destination,
            destination_name=destination_name,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            volume=volume,
            commodity=commodity,
            product_name=product_name,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=f"{FINNAIR_CARGO_LIST_URL}{full_digits}",
        )

        return FinnairTrackingResult(
            awb=full_digits,
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> FinnairTrackingResult:
        """
        Track Finnair Cargo shipment by AWB number.
        Returns FinnairTrackingResult or raises FinnairShipmentNotFoundError / FinnairTrackingError.
        """
        _, _, formatted_awb, full_digits = self.normalize_awb(awb_input)
        logger.info(f"Initiating Finnair Cargo tracking for {full_digits}")
        order_json = self._fetch_order_via_portal(full_digits, headless=headless)
        return self._parse_order_json(order_json, formatted_awb, full_digits)
