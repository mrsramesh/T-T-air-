"""
Production-Grade Tracking Client for DHL Aviation Cargo (IATA Prefix 615 - QY).
Directly queries https://aviationcargo.dhl.com/api/tracking (with Playwright fallback
to https://aviationcargo.dhl.com/track/<11-digit-awb>) using clean 11-digit AWB format.
NEVER fabricates or returns dummy/unverified data.
"""

import json
import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

import requests

from dhl_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    DHL_CARGO_API_URL,
    DHL_CARGO_DIRECT_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from dhl_tracker.models import (
    DhlFlightLeg,
    DhlMilestone,
    DhlOverview,
    DhlTrackingResult,
)

try:
    from bulk_tracker.stealth import COMPREHENSIVE_STEALTH_SCRIPT, USER_AGENTS
except Exception:
    COMPREHENSIVE_STEALTH_SCRIPT = ""
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("dhl_tracker")


class DhlTrackingError(Exception):
    """Base exception for DHL Aviation Cargo tracking."""


class DhlShipmentNotFoundError(DhlTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class DhlCargoClient:
    """
    Production-ready DHL Aviation Cargo Tracking Client (Prefix 615 / QY).
    1. Primary: Direct JSON API (https://aviationcargo.dhl.com/api/tracking?in=<11digits>&airwaybills=<11digits>).
    2. Fallback: Stealth Playwright on https://aviationcargo.dhl.com/track/<11digits>.
    """

    def __init__(self, timeout_sec: int = 20, proxy: Optional[str] = None):
        self.timeout_sec = timeout_sec
        self.proxy = proxy

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '615-65993620' or '61565993620' -> ('615', '65993620', '615-65993620', '61565993620')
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
                f"Invalid DHL Aviation Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 615."
            )

        formatted = f"{prefix}-{serial}"
        full_digits = f"{prefix}{serial}"
        return prefix, serial, formatted, full_digits

    def _fetch_via_api(self, full_digits: str) -> List[Dict[str, Any]]:
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{DHL_CARGO_DIRECT_URL}{full_digits}",
        }
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        resp = requests.get(
            DHL_CARGO_API_URL,
            params={"in": full_digits, "airwaybills": full_digits},
            headers=headers,
            proxies=proxies,
            timeout=self.timeout_sec,
        )
        if resp.status_code == 404:
            raise DhlShipmentNotFoundError(
                f"No tracking information found for DHL Aviation AWB {full_digits}."
            )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list) or not data:
            raise DhlShipmentNotFoundError(
                f"No tracking records returned for DHL Aviation AWB {full_digits}."
            )
        return data

    def _fetch_via_playwright(self, full_digits: str, headless: bool = True) -> List[Dict[str, Any]]:
        from playwright.sync_api import sync_playwright

        captured: Dict[str, Any] = {}
        with sync_playwright() as p:
            launch_kwargs: Dict[str, Any] = {"headless": headless}
            if self.proxy:
                launch_kwargs["proxy"] = {"server": self.proxy}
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
                    if "aviationcargo.dhl.com/api/tracking" in resp.url:
                        captured["status"] = resp.status
                        try:
                            captured["body"] = resp.text()
                        except Exception:
                            pass

                page.on("response", on_resp)
                page.goto(
                    f"{DHL_CARGO_DIRECT_URL}{full_digits}",
                    timeout=self.timeout_sec * 1000,
                    wait_until="networkidle",
                )
                for _ in range(15):
                    if "status" in captured:
                        break
                    page.wait_for_timeout(400)

                if "body" not in captured:
                    raise DhlTrackingError(
                        f"Timed out waiting for DHL Aviation API for {full_digits}."
                    )
                if captured.get("status") == 404:
                    raise DhlShipmentNotFoundError(
                        f"No tracking information found for DHL Aviation AWB {full_digits}."
                    )
                data = json.loads(captured["body"])
                if not isinstance(data, list) or not data:
                    raise DhlShipmentNotFoundError(
                        f"No tracking records returned for DHL Aviation AWB {full_digits}."
                    )
                return data
            finally:
                browser.close()

    def _parse_events(
        self, events: List[Dict[str, Any]], formatted_awb: str, full_digits: str
    ) -> DhlTrackingResult:
        # Sort newest first using eventDateTimeUtc or eventDateTimeLocal
        sorted_events = sorted(
            events,
            key=lambda e: str(e.get("eventDateTimeUtc") or e.get("eventDateTimeLocal") or ""),
            reverse=True,
        )
        head = sorted_events[0]

        origin = str(head.get("dhlOrg") or head.get("ppworigin") or "---").strip()
        origin_name = head.get("dhlOrgName")
        destination = str(head.get("dhlDest") or head.get("ppwdestination") or "---").strip()
        destination_name = head.get("dhlDestName")
        ppwk_orig = head.get("ppworigin")
        ppwk_dest = head.get("ppwdestination")
        route = f"{origin} -> {destination}" if origin != "---" and destination != "---" else "---"

        pcs_val = head.get("mawbPieces")
        pieces_int = int(pcs_val) if pcs_val is not None else None
        wt_val = head.get("mawbWeight")
        wt_unit = str(head.get("weightUnit") or "KG").strip()
        gross_weight = f"{wt_val} {wt_unit}" if wt_val is not None else "---"
        customs = head.get("customsstatus")

        # Extract flight / movement legs if present
        flights: List[DhlFlightLeg] = []
        seen_flights = set()
        for ev in sorted_events:
            mv = ev.get("movement")
            if mv:
                m_orig = str(ev.get("movementOrigin") or ev.get("movementOriginAcs") or origin).strip()
                m_dest = str(ev.get("movementDestination") or ev.get("movementDestinationAcs") or destination).strip()
                m_date = ev.get("movementDateFormatted") or ev.get("movementDate")
                key = (str(mv), m_orig, m_dest, str(m_date))
                if key not in seen_flights:
                    seen_flights.add(key)
                    flights.append(
                        DhlFlightLeg(
                            flight_no=str(mv),
                            origin=m_orig,
                            destination=m_dest,
                            segment=f"{m_orig} -> {m_dest}",
                            flight_date=str(m_date) if m_date else None,
                            departure_time=str(m_date) if m_date else None,
                            status=str(ev.get("eventDescription") or "Confirmed"),
                        )
                    )

        # Build milestones (skip placeholder empty-event records where both iataMapping and eventDescription are None)
        milestones: List[DhlMilestone] = []
        for idx, ev in enumerate(sorted_events):
            code = ev.get("iataMapping") or ev.get("typeCode")
            desc = ev.get("eventDescription")
            if not code and not desc:
                continue
            qty = ev.get("quantity")
            pcs_str = f"{qty} pcs" if qty is not None else None
            facility = ev.get("facility")
            loc = ev.get("eventLocation")
            desc_full = str(desc or code)
            if facility:
                desc_full = f"{desc_full} (Facility: {facility})"

            milestones.append(
                DhlMilestone(
                    timestamp=ev.get("eventDTLocal") or ev.get("eventDateTimeLocal"),
                    timestamp_utc=ev.get("eventDTUTC") or ev.get("eventDateTimeUtc"),
                    event_code=str(code or "STATUS"),
                    code=str(code or "STATUS"),
                    status=str(desc or code or "STATUS"),
                    station=loc,
                    facility=facility,
                    description=desc_full,
                    pieces=pcs_str,
                    weight=gross_weight if gross_weight != "---" else None,
                    is_latest=(len(milestones) == 0),
                )
            )

        latest_m = milestones[0] if milestones else None
        if latest_m:
            latest_activity = f"{latest_m.code} - {latest_m.status}" if latest_m.code != latest_m.status else latest_m.status
            latest_station = latest_m.station or origin
            latest_time = latest_m.timestamp
            overall_status = latest_m.status
            if latest_m.code == "DLV" or "delivered" in latest_m.status.lower():
                overall_status = "Delivered"
        else:
            overall_status = "Booked / Registered"
            latest_activity = f"AWB Registered ({origin} -> {destination})"
            latest_station = origin
            latest_time = None

        overview = DhlOverview(
            awb=full_digits,
            formatted_awb=formatted_awb,
            origin=origin,
            origin_name=origin_name,
            destination=destination,
            destination_name=destination_name,
            ppwk_origin=ppwk_orig,
            ppwk_destination=ppwk_dest,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            customs_status=customs,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=f"{DHL_CARGO_DIRECT_URL}{full_digits}",
        )

        return DhlTrackingResult(
            awb=full_digits,
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> DhlTrackingResult:
        """
        Track DHL Aviation Cargo shipment by AWB number.
        Returns DhlTrackingResult or raises DhlShipmentNotFoundError / DhlTrackingError.
        """
        _, _, formatted_awb, full_digits = self.normalize_awb(awb_input)
        logger.info(f"Initiating DHL Aviation Cargo tracking for {full_digits}")

        try:
            events = self._fetch_via_api(full_digits)
        except DhlShipmentNotFoundError:
            raise
        except Exception as api_err:
            logger.warning(f"DHL direct API failed for {full_digits} ({api_err}); trying Playwright fallback.")
            try:
                events = self._fetch_via_playwright(full_digits, headless=headless)
            except DhlShipmentNotFoundError:
                raise
            except Exception as pw_err:
                raise DhlTrackingError(
                    f"DHL Aviation Cargo tracking failed for {formatted_awb}: {pw_err}"
                ) from pw_err

        return self._parse_events(events, formatted_awb, full_digits)
