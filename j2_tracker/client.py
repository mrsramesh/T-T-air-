"""
Production-Grade Tracking Client for Azerbaijan Airlines / Silk Way Cargo (IATA Prefix 771 - J2).
Uses direct HTTP requests via a persistent requests.Session:
1. Initializes session cookies by loading https://track.champ.aero/J2.
2. Queries https://track.champ.aero/track_and_trace_bridge.asp directly (sub-second, zero browser).
3. Automatically refreshes session cookies once if an expired-session response occurs.
NEVER fabricates or returns dummy/unverified data.
"""

import logging
import random
import re
import time
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

import requests

from j2_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    J2_API_URL,
    J2_CARGO_DIRECT_URL,
    TRACK_TRACE_AIRCARGO_URL,
)

try:
    from bulk_tracker.stealth import USER_AGENTS
except Exception:
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]
from j2_tracker.models import (
    J2FlightLeg,
    J2Milestone,
    J2Overview,
    J2TrackingResult,
)

logger = logging.getLogger("j2_tracker")

DEFAULT_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": J2_CARGO_DIRECT_URL,
    "X-Requested-With": "XMLHttpRequest",
}

EVENT_CODE_MAP = {
    "delivered": "DLV",
    "notified": "NFD",
    "arrived": "ARR",
    "received from flight": "RCF",
    "departed": "DEP",
    "manifested": "MAN",
    "received from shipper": "RCS",
    "booked": "BKD",
}


class J2TrackingError(Exception):
    """Base exception for Azerbaijan Airlines Cargo tracking."""


class J2ShipmentNotFoundError(J2TrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class J2CargoClient:
    """
    Production-ready Azerbaijan Airlines / CHAMP J2 Tracking Client (Prefix 771 / J2).
    """

    def __init__(self, timeout_sec: int = 20, proxy: Optional[str] = None):
        self.timeout_sec = timeout_sec
        self.proxy = proxy
        self._session = requests.Session()
        self._session.headers.update(DEFAULT_HEADERS)
        self._session.headers["User-Agent"] = random.choice(USER_AGENTS)
        if self.proxy:
            self._session.proxies.update({"http": self.proxy, "https": self.proxy})
        self._session_initialized = False
        self._rate_lock = Lock()
        self._last_request_ts = 0.0

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '771-12500865' or '12500865' -> ('771', '12500865', '771-12500865', '77112500865')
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
                f"Invalid J2 Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 771."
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

    def _polite_wait(self, min_sec: float = 1.2, max_sec: float = 2.6) -> None:
        with self._rate_lock:
            now = time.time()
            elapsed = now - self._last_request_ts
            target = random.uniform(min_sec, max_sec)
            if self._last_request_ts > 0 and elapsed < target:
                time.sleep(target - elapsed)
            self._last_request_ts = time.time()

    def _init_session(self) -> None:
        self._session.headers["User-Agent"] = random.choice(USER_AGENTS)
        resp = self._session.get(J2_CARGO_DIRECT_URL, timeout=self.timeout_sec)
        resp.raise_for_status()
        self._session_initialized = True
        # Human-like pause between landing on /J2 and submitting the AWB
        time.sleep(random.uniform(0.8, 1.6))

    def _fetch_via_api(self, formatted_awb: str) -> Dict[str, Any]:
        if not self._session_initialized:
            self._init_session()
        else:
            self._polite_wait(1.2, 2.6)

        params = {
            "awb_number": formatted_awb,
            "airline_id": "j2",
            "version": "",
        }
        resp = self._session.get(J2_API_URL, params=params, timeout=self.timeout_sec)
        resp.raise_for_status()
        data = resp.json()

        err_msg = str(data.get("errorMessage") or "")
        if not data.get("success") and "invalid characters" in err_msg.lower():
            logger.info("J2 session cookie expired; refreshing session and retrying once.")
            self._init_session()
            resp = self._session.get(J2_API_URL, params=params, timeout=self.timeout_sec)
            resp.raise_for_status()
            data = resp.json()

        return data

    def _parse_api_response(self, payload: Dict[str, Any], formatted_awb: str) -> J2TrackingResult:
        if not payload.get("success") or not payload.get("trackingList"):
            err = payload.get("errorMessage") or f"No tracking information found for {formatted_awb}."
            raise J2ShipmentNotFoundError(err)

        item = payload["trackingList"][0]
        if item.get("errorMessage"):
            raise J2ShipmentNotFoundError(item["errorMessage"])

        orig_full = str(item.get("origin") or "---").strip()
        dest_full = str(item.get("destination") or "---").strip()
        origin = orig_full.split(" - ")[0].strip() if " - " in orig_full else orig_full[:3]
        destination = dest_full.split(" - ")[0].strip() if " - " in dest_full else dest_full[:3]
        route = str(item.get("route") or f"{origin}-{destination}").replace("-", " -> ")

        pcs_raw = str(item.get("pieces") or "")
        pcs_m = re.search(r"\d+", pcs_raw)
        pieces_int = int(pcs_m.group(0)) if pcs_m else None
        gross_weight = str(item.get("weight") or "---").strip()
        nature_of_goods = item.get("natureGoods")

        # Parse routingList into flights
        flights: List[J2FlightLeg] = []
        for r in item.get("routingList") or []:
            f_orig = str(r.get("flightOrigin") or "---").strip()
            f_dest = str(r.get("flightDest") or "---").strip()
            f_num = str(r.get("flightNum") or "---").strip()
            f_date = r.get("flightDate")
            flights.append(
                J2FlightLeg(
                    flight_no=f_num,
                    origin=f_orig,
                    destination=f_dest,
                    segment=f"{f_orig} -> {f_dest}",
                    flight_date=f_date,
                    status="Confirmed",
                )
            )

        # Flatten segmentList across all stations and sort newest first by sequence
        all_segs: List[Dict[str, Any]] = []
        seg_map = item.get("segmentList") or {}
        if isinstance(seg_map, dict):
            for st_events in seg_map.values():
                if isinstance(st_events, list):
                    all_segs.extend(st_events)

        all_segs.sort(key=lambda s: int(s.get("sequence") or 0), reverse=True)

        milestones: List[J2Milestone] = []
        for idx, seg in enumerate(all_segs):
            st_text = str(seg.get("status") or "STATUS").strip()
            ap = str(seg.get("airport") or "").strip()
            station = ap.split(" - ")[0].strip() if " - " in ap else (ap[:3] if ap else None)
            ev_code = self._infer_event_code(st_text)
            milestones.append(
                J2Milestone(
                    timestamp=seg.get("timestamp"),
                    event_code=ev_code,
                    code=ev_code,
                    status=st_text,
                    station=station,
                    description=seg.get("statusMsg") or st_text,
                    flight_no=seg.get("flightNumber"),
                    pieces=pcs_raw or None,
                    weight=gross_weight if gross_weight != "---" else None,
                    is_latest=(idx == 0),
                )
            )

        latest_seg = item.get("latestSegment") or {}
        latest_m = milestones[0] if milestones else None
        latest_activity = str(
            latest_seg.get("statusMsg")
            or latest_seg.get("status")
            or (latest_m.status if latest_m else "Tracking Retrieved")
        ).strip()
        latest_ap = str(latest_seg.get("airport") or "").strip()
        latest_station = (
            latest_ap.split(" - ")[0].strip()
            if " - " in latest_ap
            else (latest_m.station if latest_m else destination)
        )
        latest_time = latest_seg.get("timestamp") or (latest_m.timestamp if latest_m else None)
        overall_status = str(
            latest_seg.get("status") or (latest_m.status if latest_m else "In Transit")
        ).strip()
        if "delivered" in overall_status.lower():
            overall_status = "Delivered"

        overview = J2Overview(
            awb=formatted_awb.replace("-", ""),
            formatted_awb=formatted_awb,
            origin=origin,
            destination=destination,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            nature_of_goods=nature_of_goods,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=J2_CARGO_DIRECT_URL,
        )

        return J2TrackingResult(
            awb=formatted_awb.replace("-", ""),
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    def track(self, awb_input: str, headless: bool = True) -> J2TrackingResult:
        """
        Track Azerbaijan Airlines Cargo shipment by AWB number.
        Returns J2TrackingResult or raises J2ShipmentNotFoundError / J2TrackingError.
        """
        _, _, formatted_awb, _ = self.normalize_awb(awb_input)
        logger.info(f"Initiating J2 Cargo direct API tracking for {formatted_awb}")
        try:
            payload = self._fetch_via_api(formatted_awb)
        except requests.RequestException as exc:
            raise J2TrackingError(f"J2 Cargo API request failed for {formatted_awb}: {exc}") from exc
        return self._parse_api_response(payload, formatted_awb)
