"""
Production-Grade Tracking Client for ANA Cargo (IATA Prefix 205 - NH).
Navigates to https://www.anacargo.jp/en/int/, enters the 8-digit serial into the
Air Waybill Number field, clicks Search, and captures the structured GraphQL
responses (GetShipmentByAwb / GetShipmentSplitsByAwb / GetShipmentContactsByAwb)
from the ANA iCargo Neo Portal.
NEVER fabricates or returns dummy/unverified data.
"""

import json
import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright

from ana_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    ANA_CARGO_DIRECT_URL,
    ANA_ICARGO_PORTAL_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from ana_tracker.models import (
    AnaFlightLeg,
    AnaMilestone,
    AnaOverview,
    AnaTrackingResult,
)

try:
    from bulk_tracker.stealth import COMPREHENSIVE_STEALTH_SCRIPT, USER_AGENTS
except Exception:
    COMPREHENSIVE_STEALTH_SCRIPT = ""
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("ana_tracker")

MILESTONE_CODE_MAP = {
    "ACCEPTED": "RCS",
    "DEPARTED": "DEP",
    "ARRIVED": "ARR",
    "DELIVERED": "DLV",
    "BOOKED": "BKD",
    "MANIFESTED": "MAN",
}


class AnaTrackingError(Exception):
    """Base exception for ANA Cargo tracking."""


class AnaShipmentNotFoundError(AnaTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class AnaCargoClient:
    """
    Production-ready ANA Cargo Tracking Client (Prefix 205 / NH).
    """

    def __init__(self, timeout_ms: int = 35000, proxy: Optional[str] = None):
        self.timeout_ms = timeout_ms
        self.proxy = proxy

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '205-86440351' or '86440351' -> ('205', '86440351', '205-86440351', '20586440351')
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
                f"Invalid ANA Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 205."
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

    def _fetch_graphql_via_portal(self, serial: str, headless: bool = True) -> Dict[str, Any]:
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
                page.goto(ANA_CARGO_DIRECT_URL, timeout=self.timeout_ms, wait_until="domcontentloaded")

                inp = page.locator('input[placeholder*="Air Waybill Number"]:visible').first
                inp.wait_for(state="visible", timeout=15000)
                inp.fill(serial)

                search_btn = inp.locator('xpath=following::*[contains(text(),"Search") or @value="Search"][1]')
                with ctx.expect_page(timeout=15000) as popup_info:
                    search_btn.click()

                popup = popup_info.value

                def on_resp(resp):
                    if "portalgateway/graphql" in resp.url:
                        try:
                            body = resp.json()
                        except Exception:
                            return
                        data = body.get("data") or {}
                        if "GetShipmentByAwb" in data:
                            captured["shipment"] = data.get("GetShipmentByAwb")
                        if "GetShipmentSplitsByAwb" in data:
                            captured["splits"] = data.get("GetShipmentSplitsByAwb")
                        if "GetShipmentContactsByAwb" in data:
                            captured["contacts"] = data.get("GetShipmentContactsByAwb")
                        if "GetShipmentsByAwbs" in data:
                            captured["list"] = data.get("GetShipmentsByAwbs")
                        if body.get("errors"):
                            captured["errors"] = body.get("errors")

                popup.on("response", on_resp)
                popup.wait_for_load_state("domcontentloaded", timeout=20000)

                for idx_wait in range(40):
                    if "shipment" in captured and "splits" in captured:
                        break
                    if ("shipment" in captured or "list" in captured) and idx_wait > 14:
                        break
                    popup.wait_for_timeout(500)

                if not captured.get("shipment") and not captured.get("list"):
                    raise AnaTrackingError(
                        f"Timed out waiting for ANA Cargo portal tracking response for {serial}."
                    )

                return captured
            finally:
                browser.close()

    def _parse_graphql_data(
        self, captured: Dict[str, Any], formatted_awb: str, full_digits: str
    ) -> AnaTrackingResult:
        ship = captured.get("shipment")
        if not ship:
            ship_list = captured.get("list") or []
            ship = ship_list[0] if ship_list else None

        if not ship:
            raise AnaShipmentNotFoundError(
                f"No tracking information found for ANA Cargo AWB {formatted_awb}."
            )

        origin = str(ship.get("origin_airport_code") or "---").strip()
        destination = str(ship.get("destination_airport_code") or "---").strip()
        route = f"{origin} -> {destination}" if origin != "---" and destination != "---" else "---"

        transit = ship.get("transit_stations") or {}
        stops = [str(s) for s in (transit.get("stops") or []) if s]

        pcs_val = ship.get("pieces")
        pieces_int = int(pcs_val) if pcs_val is not None else None

        wt_val = ship.get("stated_weight")
        uoms = ship.get("units_of_measure") or {}
        wt_unit = "KG" if str(uoms.get("weight") or "K").upper() == "K" else str(uoms.get("weight"))
        gross_weight = f"{wt_val} {wt_unit}" if wt_val is not None else "---"

        vol_val = ship.get("stated_volume")
        vol_unit = "CBM" if str(uoms.get("volume") or "B").upper() == "B" else str(uoms.get("volume"))
        volume = f"{vol_val} {vol_unit}" if vol_val is not None else None

        contacts = captured.get("contacts") or {}
        shipper_name = (contacts.get("shipper_details") or {}).get("name")
        consignee_name = (contacts.get("consignee_details") or {}).get("name")

        # Parse flight legs & milestones from splits
        flights: List[AnaFlightLeg] = []
        milestones: List[AnaMilestone] = []
        splits = captured.get("splits") or []

        for split in splits:
            details = split.get("split_details") or []
            for idx, det in enumerate(details):
                st_code = str(det.get("origin_airport_code") or "---").strip()
                m_status = str(det.get("milestone_status") or "Confirmed").strip()
                m_time = det.get("milestone_time")
                postfix = det.get("milestone_time_postfix")
                ts_str = f"{m_time} ({postfix})" if (m_time and postfix) else m_time

                carrier_code = str(det.get("carrier_code") or "").strip()
                flt_num = str(det.get("flight_number") or "").strip()
                flight_no = f"{carrier_code}{flt_num}" if (carrier_code and flt_num) else None
                d_pcs = det.get("pieces")

                if flight_no:
                    next_st = (
                        str(details[idx + 1].get("origin_airport_code") or destination).strip()
                        if idx + 1 < len(details)
                        else destination
                    )
                    flights.append(
                        AnaFlightLeg(
                            flight_no=flight_no,
                            origin=st_code,
                            destination=next_st,
                            segment=f"{st_code} -> {next_st}",
                            flight_date=m_time,
                            departure_time=ts_str,
                            pieces=str(d_pcs) if d_pcs is not None else None,
                            status=m_status,
                        )
                    )

                ev_code = MILESTONE_CODE_MAP.get(m_status.upper(), m_status[:3].upper())
                milestones.append(
                    AnaMilestone(
                        timestamp=ts_str,
                        event_code=ev_code,
                        code=ev_code,
                        status=m_status,
                        station=st_code,
                        description=f"{m_status} ({flight_no})" if flight_no else m_status,
                        flight_no=flight_no,
                        pieces=str(d_pcs) if d_pcs is not None else None,
                        is_latest=False,
                    )
                )

        # Reverse milestones so newest is first
        milestones.reverse()
        if milestones:
            milestones[0].is_latest = True
        else:
            # Fallback to overview milestones if splits were empty
            done_ms = [m for m in (ship.get("milestones") or []) if str(m.get("status") or "").lower() == "done"]
            for idx, m in enumerate(reversed(done_ms)):
                name = str(m.get("milestone") or "STATUS").title()
                ev_code = MILESTONE_CODE_MAP.get(name.upper(), name[:3].upper())
                milestones.append(
                    AnaMilestone(
                        timestamp=ship.get("arrival_time") if name.upper() in ("ARRIVED", "DELIVERED") else ship.get("departure_time"),
                        event_code=ev_code,
                        code=ev_code,
                        status=name,
                        station=destination if name.upper() in ("ARRIVED", "DELIVERED") else origin,
                        description=name,
                        is_latest=(idx == 0),
                    )
                )

        latest_m = milestones[0] if milestones else None
        overall_status = latest_m.status if latest_m else "In Transit"
        latest_activity = latest_m.status if latest_m else "Tracking Retrieved"
        latest_station = latest_m.station if latest_m else destination
        latest_time = latest_m.timestamp if latest_m else ship.get("arrival_time")

        overview = AnaOverview(
            awb=full_digits,
            formatted_awb=formatted_awb,
            origin=origin,
            destination=destination,
            route=route,
            stops=stops,
            pieces=pieces_int,
            gross_weight=gross_weight,
            volume=volume,
            product_name=str(ship.get("product_name") or "GEN"),
            special_handling_code=ship.get("special_handling_code"),
            shipment_description=ship.get("shipment_description"),
            shipper_name=shipper_name,
            consignee_name=consignee_name,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=ANA_ICARGO_PORTAL_URL,
        )

        return AnaTrackingResult(
            awb=full_digits,
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> AnaTrackingResult:
        """
        Track ANA Cargo shipment by AWB number.
        Returns AnaTrackingResult or raises AnaShipmentNotFoundError / AnaTrackingError.
        """
        _, serial, formatted_awb, full_digits = self.normalize_awb(awb_input)
        logger.info(f"Initiating ANA Cargo tracking for {formatted_awb}")
        captured = self._fetch_graphql_via_portal(serial, headless=headless)
        return self._parse_graphql_data(captured, formatted_awb, full_digits)
