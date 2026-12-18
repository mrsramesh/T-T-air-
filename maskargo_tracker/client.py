"""
Production-Grade Tracking Client for MASkargo / Malaysia Airlines Cargo (IATA Prefix 232 - MH).
Directly queries https://www.maskargo.com/bin/mh/revamp/maskargo/shipment/tracking
in 100% background HTTP mode (sub-second response, zero browser overhead).
NEVER fabricates or returns dummy/unverified data.
"""

import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

import requests

from maskargo_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    MASKARGO_API_URL,
    MASKARGO_DIRECT_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from maskargo_tracker.models import (
    MaskargoFlightLeg,
    MaskargoMilestone,
    MaskargoOverview,
    MaskargoTrackingResult,
)

try:
    from bulk_tracker.stealth import USER_AGENTS
except Exception:
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("maskargo_tracker")

EVENT_CODE_MAP = {
    "cargo delivered": "DLV",
    "delivered": "DLV",
    "notified": "NFD",
    "arrived destination": "ARR",
    "arrived": "ARR",
    "received from flight": "RCF",
    "departed": "DEP",
    "manifested": "MAN",
    "good manifested": "MAN",
    "received from shipper": "RCS",
    "booking": "BKD",
}


class MaskargoTrackingError(Exception):
    """Base exception for MASkargo tracking."""


class MaskargoShipmentNotFoundError(MaskargoTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class MaskargoClient:
    """
    Production-ready MASkargo Tracking Client (Prefix 232 / MH).
    """

    def __init__(self, timeout_sec: int = 20, proxy: Optional[str] = None):
        self.timeout_sec = timeout_sec
        self.proxy = proxy

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '232-18751202' or '18751202' -> ('232', '18751202', '232-18751202', '23218751202')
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
                f"Invalid MASkargo AWB '{awb_input}'. Expected 8-digit serial after prefix 232."
            )

        formatted = f"{prefix}-{serial}"
        full_digits = f"{prefix}{serial}"
        return prefix, serial, formatted, full_digits

    @staticmethod
    def _infer_event_code(status_text: str) -> str:
        low = status_text.lower()
        for key, code in EVENT_CODE_MAP.items():
            if key in low:
                return code
        return "STATUS"

    def _fetch_api(self, serial: str, full_digits: str) -> Dict[str, Any]:
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{MASKARGO_DIRECT_URL}?prefixNumber={AIRLINE_PREFIX}&awbNumber={serial}",
        }
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        resp = requests.get(
            MASKARGO_API_URL,
            params={"awbShipmentTrackingNumber": full_digits},
            headers=headers,
            proxies=proxies,
            timeout=self.timeout_sec,
        )
        if resp.status_code in (404, 500):
            try:
                err_json = resp.json()
                err_msg = err_json.get("status") or err_json.get("message") or ""
            except Exception:
                err_msg = ""
            raise MaskargoShipmentNotFoundError(
                f"No tracking information found for MASkargo AWB {AIRLINE_PREFIX}-{serial}"
                + (f" ({err_msg})" if err_msg else ".")
            )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict) or not payload.get("data"):
            raise MaskargoShipmentNotFoundError(
                f"Empty tracking response for MASkargo AWB {AIRLINE_PREFIX}-{serial}."
            )
        return payload

    def _parse_api_response(
        self, payload: Dict[str, Any], serial: str, formatted_awb: str, full_digits: str
    ) -> MaskargoTrackingResult:
        data = payload.get("data") or {}
        if not data:
            raise MaskargoShipmentNotFoundError(
                f"No tracking information found for MASkargo AWB {formatted_awb}."
            )

        routing = data.get("routing") or {}
        orig_obj = routing.get("origin") or {}
        dest_obj = routing.get("destStation") or {}
        origin = str(orig_obj.get("stationCode") or "---").strip()
        origin_name = orig_obj.get("stationName")
        destination = str(dest_obj.get("stationCode") or "---").strip()
        destination_name = dest_obj.get("stationName")
        route = f"{origin} -> {destination}" if origin != "---" and destination != "---" else "---"

        stops = [
            str(t.get("station")).strip()
            for t in (routing.get("transfer") or [])
            if isinstance(t, dict) and t.get("station")
        ]

        pcs_val = data.get("pieces")
        pieces_int = int(pcs_val) if pcs_val is not None else None

        wt_obj = data.get("weight") or {}
        wt_val = wt_obj.get("value")
        wt_unit = wt_obj.get("unit") or "kg"
        gross_weight = f"{wt_val} {wt_unit}" if wt_val is not None else "---"

        vol_obj = data.get("volume") or {}
        vol_val = vol_obj.get("value")
        vol_unit = vol_obj.get("unit") or "MC"
        volume = f"{vol_val} {vol_unit}" if vol_val is not None else None

        # Parse history (oldest first -> reverse to newest first)
        raw_history = list(data.get("history") or [])
        raw_history.reverse()

        milestones: List[MaskargoMilestone] = []
        flights_map: Dict[str, MaskargoFlightLeg] = {}

        for idx, h in enumerate(raw_history):
            st_text = str(h.get("status") or "STATUS").strip()
            desc = str(h.get("description") or st_text).strip()
            station = str(h.get("station") or "").strip() or None
            ts = h.get("timestamp")
            h_pcs = h.get("pieces")
            h_wt_obj = h.get("weight") or {}
            h_wt = h_wt_obj.get("value")
            h_wt_unit = h_wt_obj.get("unit") or "kg"

            fl_obj = h.get("flight") or {}
            fl_raw = str(fl_obj.get("flightNumber") or "").strip()
            flight_no: Optional[str] = None
            flight_date: Optional[str] = None
            if fl_raw:
                parts = [p.strip() for p in fl_raw.split(",")]
                flight_no = parts[0]
                if len(parts) > 1:
                    flight_date = parts[1]
                if flight_no and flight_no not in flights_map:
                    f_orig = station or origin
                    f_dest = stops[0] if (stops and f_orig == origin) else destination
                    flights_map[flight_no] = MaskargoFlightLeg(
                        flight_no=flight_no,
                        origin=f_orig,
                        destination=f_dest,
                        segment=f"{f_orig} -> {f_dest}",
                        flight_date=flight_date,
                        departure_time=ts,
                        pieces=str(h_pcs) if h_pcs is not None else None,
                        weight=f"{h_wt} {h_wt_unit}" if h_wt is not None else None,
                        status=st_text.title(),
                    )

            ev_code = self._infer_event_code(st_text)
            milestones.append(
                MaskargoMilestone(
                    timestamp=ts,
                    event_code=ev_code,
                    code=ev_code,
                    status=st_text.title(),
                    station=station,
                    description=desc,
                    flight_no=flight_no,
                    pieces=str(h_pcs) if h_pcs is not None else None,
                    weight=f"{h_wt} {h_wt_unit}" if h_wt is not None else None,
                    is_latest=(idx == 0),
                )
            )

        flights = list(reversed(list(flights_map.values())))
        latest_m = milestones[0] if milestones else None
        raw_overall = str(data.get("status") or "").strip()
        overall_status = raw_overall.title() if raw_overall else (latest_m.status if latest_m else "In Transit")
        if "delivered" in overall_status.lower():
            overall_status = "Delivered"

        latest_activity = latest_m.description if latest_m else overall_status
        latest_station = latest_m.station if latest_m else destination
        latest_time = latest_m.timestamp if latest_m else None

        overview = MaskargoOverview(
            awb=full_digits,
            formatted_awb=formatted_awb,
            origin=origin,
            origin_name=origin_name,
            destination=destination,
            destination_name=destination_name,
            stops=stops,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            volume=volume,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=f"{MASKARGO_DIRECT_URL}?prefixNumber={AIRLINE_PREFIX}&awbNumber={serial}",
        )

        return MaskargoTrackingResult(
            awb=full_digits,
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> MaskargoTrackingResult:
        """
        Track MASkargo shipment by AWB number.
        Returns MaskargoTrackingResult or raises MaskargoShipmentNotFoundError / MaskargoTrackingError.
        """
        _, serial, formatted_awb, full_digits = self.normalize_awb(awb_input)
        logger.info(f"Initiating MASkargo tracking for {formatted_awb}")
        payload = self._fetch_api(serial, full_digits)
        return self._parse_api_response(payload, serial, formatted_awb, full_digits)
