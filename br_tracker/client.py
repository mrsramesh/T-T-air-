"""
Production-Grade Tracking Client for EVA Air Cargo (IATA Prefix 695 - BR).
Uses direct HTTP requests via httpx.AsyncClient with session cookie warm-up:
- No Playwright, no browser automation, and no hardcoded cookies.
- Warms up session cookies via GET BR_INDEX_URL before calling QuickTrackingGet & QuickTrackingDetail.
- Automatically re-warms session once if Akamai/WAF returns "Request Rejected" HTML.
- Extracts embedded QUTR01DetailData JSON from QuickTrackingDetail and merges with QuickTrackingGet.
- Polite human-like pacing and bounded retries on transient errors.
- NEVER fabricates or returns dummy/unverified data.
"""

import asyncio
import concurrent.futures
import json
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from br_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    BR_DETAIL_API_URL,
    BR_INDEX_URL,
    BR_ORIGIN,
    BR_TRACK_API_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from br_tracker.models import (
    BRCustomStatus,
    BRFlightLeg,
    BRMilestone,
    BROverview,
    BRTrackingResult,
)

try:
    from bulk_tracker.stealth import USER_AGENTS
except Exception:
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("br_tracker")

EVENT_STATUS_MAP = {
    "DLV": "Delivered",
    "AWD": "Documents Delivered",
    "AWR": "Documents Received",
    "NFD": "Notified",
    "RCF": "Received from Flight",
    "ARR": "Arrived",
    "DEP": "Departed",
    "MAN": "Manifested",
    "PRE": "Prepared for Flight",
    "RCS": "Accepted",
    "BKD": "Booked",
    "FOH": "Freight on Hand",
}

QUTR_DETAIL_RE = re.compile(r"var\s+QUTR01DetailData\s*=\s*(\{.*?\});", re.S)


class BRTrackingError(Exception):
    """Base exception for EVA Air Cargo tracking."""


class BRShipmentNotFoundError(BRTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class BRCargoClient:
    """
    Production-ready EVA Air Cargo Tracking Client (Prefix 695 / BR).
    """

    def __init__(self, timeout_sec: int = 25, proxy: Optional[str] = None):
        self.timeout_sec = timeout_sec
        self.proxy = proxy
        self._rate_lock: Optional[asyncio.Lock] = None
        self._last_request_ts: float = 0.0

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted_awb, full_digits).
        Examples:
          '695-61432475' -> ('695', '61432475', '695-61432475', '69561432475')
          '69561432475'  -> ('695', '61432475', '695-61432475', '69561432475')
          '61432475'     -> ('695', '61432475', '695-61432475', '69561432475')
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

        if prefix != AIRLINE_PREFIX:
            raise ValueError(
                f"Invalid EVA Air prefix '{prefix}' in '{awb_input}'. Expected prefix {AIRLINE_PREFIX}."
            )
        if len(serial) != 8:
            raise ValueError(
                f"Invalid EVA Air AWB '{awb_input}'. Expected 8-digit serial after prefix {AIRLINE_PREFIX}."
            )

        formatted = f"{prefix}-{serial}"
        full_digits = f"{prefix}{serial}"
        return prefix, serial, formatted, full_digits

    def _get_rate_lock(self) -> asyncio.Lock:
        if self._rate_lock is None:
            self._rate_lock = asyncio.Lock()
        return self._rate_lock

    async def _polite_wait(self, min_sec: float = 1.0, max_sec: float = 2.2) -> None:
        async with self._get_rate_lock():
            now = time.monotonic()
            elapsed = now - self._last_request_ts
            target = random.uniform(min_sec, max_sec)
            if self._last_request_ts > 0 and elapsed < target:
                await asyncio.sleep(target - elapsed)
            self._last_request_ts = time.monotonic()

    @staticmethod
    def _is_waf_rejected(text: str) -> bool:
        low = (text or "").lower()
        return "request rejected" in low or "the requested url was rejected" in low

    async def _warm_up_session(self, client: httpx.AsyncClient, ua: str) -> None:
        client.cookies.clear()
        resp = await client.get(
            BR_INDEX_URL,
            headers={
                "User-Agent": ua,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        resp.raise_for_status()
        await asyncio.sleep(random.uniform(0.5, 1.1))

    async def _fetch_quick_tracking_get(
        self, client: httpx.AsyncClient, serial: str, ua: str
    ) -> Optional[Dict[str, Any]]:
        payload = {
            "prefix": AIRLINE_PREFIX,
            "AWBNo": serial,
            "_isRobot": "N",
            "_verification_code": "",
            "_verification_id": "",
        }
        headers = {
            "User-Agent": ua,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": BR_ORIGIN,
            "Referer": BR_INDEX_URL,
            "X-Requested-With": "XMLHttpRequest",
        }
        for attempt in range(2):
            await self._polite_wait(0.8, 1.6)
            resp = await client.post(BR_TRACK_API_URL, data=payload, headers=headers)
            if self._is_waf_rejected(resp.text) or resp.status_code in (403, 406):
                if attempt == 0:
                    logger.info("EVA Air QuickTrackingGet WAF-rejected; re-warming session.")
                    await self._warm_up_session(client, ua)
                    continue
                raise BRTrackingError("EVA Air QuickTrackingGet rejected by WAF after re-warm.")
            if resp.status_code in (429, 500, 502, 503, 504):
                raise BRTrackingError(f"EVA Air QuickTrackingGet returned HTTP {resp.status_code}.")
            resp.raise_for_status()
            try:
                return resp.json()
            except Exception as exc:
                if attempt == 0:
                    logger.info("EVA Air QuickTrackingGet non-JSON (%s); re-warming session.", exc)
                    await self._warm_up_session(client, ua)
                    continue
                raise BRTrackingError(f"EVA Air QuickTrackingGet returned invalid JSON: {exc}") from exc
        return None

    async def _fetch_quick_tracking_detail(
        self, client: httpx.AsyncClient, serial: str, ua: str
    ) -> Optional[Dict[str, Any]]:
        payload = {
            "prefix": AIRLINE_PREFIX,
            "AWBNo": serial,
        }
        headers = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": BR_ORIGIN,
            "Referer": BR_INDEX_URL,
        }
        for attempt in range(2):
            await self._polite_wait(0.8, 1.6)
            resp = await client.post(BR_DETAIL_API_URL, data=payload, headers=headers)
            if self._is_waf_rejected(resp.text) or resp.status_code in (403, 406):
                if attempt == 0:
                    logger.info("EVA Air QuickTrackingDetail WAF-rejected; re-warming session.")
                    await self._warm_up_session(client, ua)
                    continue
                raise BRTrackingError("EVA Air QuickTrackingDetail rejected by WAF after re-warm.")
            if resp.status_code in (429, 500, 502, 503, 504):
                raise BRTrackingError(f"EVA Air QuickTrackingDetail returned HTTP {resp.status_code}.")
            resp.raise_for_status()
            match = QUTR_DETAIL_RE.search(resp.text)
            if not match:
                if attempt == 0 and ("not found" not in resp.text.lower() and "no data" not in resp.text.lower()):
                    logger.info("QUTR01DetailData missing in QuickTrackingDetail; re-warming session.")
                    await self._warm_up_session(client, ua)
                    continue
                return None
            try:
                return json.loads(match.group(1))
            except Exception as exc:
                if attempt == 0:
                    await self._warm_up_session(client, ua)
                    continue
                raise BRTrackingError(f"Failed to parse QUTR01DetailData JSON: {exc}") from exc
        return None

    @staticmethod
    def _clean_flight_no(val: Optional[str]) -> str:
        return " ".join((val or "").split()).strip()

    def _merge_results(
        self,
        get_data: Optional[Dict[str, Any]],
        detail_data: Optional[Dict[str, Any]],
        formatted_awb: str,
        full_digits: str,
    ) -> BRTrackingResult:
        g = get_data if isinstance(get_data, dict) else {}
        d = detail_data if isinstance(detail_data, dict) else {}

        origin = (g.get("From") or d.get("DEP") or "").strip().upper()
        destination = (g.get("To") or d.get("ARR") or "").strip().upper()

        if not origin or not destination:
            raise BRShipmentNotFoundError(
                f"EVA Air Cargo shipment {formatted_awb} not found."
            )

        origin_name = (g.get("FromName") or d.get("DEPName") or "").strip() or None
        destination_name = (g.get("ToName") or d.get("ARRName") or "").strip() or None

        pieces_raw = g.get("TotalPieces") if g.get("TotalPieces") is not None else d.get("Pieces")
        pieces: Optional[int] = None
        if pieces_raw is not None:
            try:
                pieces = int(pieces_raw)
            except (TypeError, ValueError):
                pieces = None

        wt_raw = g.get("TotalWeight") if g.get("TotalWeight") is not None else d.get("Weight")
        gross_weight = f"{wt_raw} kg" if wt_raw is not None else None

        # Merge FlightInfoList (from QuickTrackingGet) with ConsignmentList[0].ItineraryList (from QUTR01DetailData)
        flight_info_by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        for fi in g.get("FlightInfoList") or []:
            if not isinstance(fi, dict):
                continue
            fno = self._clean_flight_no(fi.get("FlightNo"))
            dep = (fi.get("Departure") or "").strip().upper()
            arr = (fi.get("Arrival") or "").strip().upper()
            flight_info_by_key[(fno, dep, arr)] = fi

        consignments = d.get("ConsignmentList") or []
        itinerary_list = (
            (consignments[0].get("ItineraryList") or [])
            if consignments and isinstance(consignments[0], dict)
            else []
        )

        flights: List[BRFlightLeg] = []
        seen_flights = set()

        for leg in itinerary_list:
            if not leg or not isinstance(leg, dict):
                continue
            fno = self._clean_flight_no(leg.get("FlightNo"))
            dep = (leg.get("Departure") or "").strip().upper() or origin
            arr = (leg.get("Arrival") or "").strip().upper() or destination
            if not fno:
                continue
            key = (fno, dep, arr)
            seen_flights.add(key)
            fi = flight_info_by_key.get(key) or {}
            leg_wt = fi.get("Weight") if fi.get("Weight") is not None else leg.get("Weight")
            flights.append(
                BRFlightLeg(
                    flight_no=fno,
                    origin=dep,
                    destination=arr,
                    segment=f"{dep}-{arr}",
                    departure_date=(leg.get("DepartureDate") or fi.get("DepartureDate") or "").strip() or None,
                    departure_time=(leg.get("DepartureTime") or fi.get("DepartureTime") or "").strip() or None,
                    arrival_date=(leg.get("ArrivalDate") or fi.get("ArrivalDate") or "").strip() or None,
                    arrival_time=(leg.get("ArrivalTime") or fi.get("ArrivalTime") or "").strip() or None,
                    flight_time=(fi.get("FlightTime") or leg.get("FlightTime") or "").strip() or None,
                    aircraft_type=(leg.get("AircraftType") or fi.get("AircraftType") or "").strip() or None,
                    flight_type=(leg.get("FlightType") or fi.get("FlightType") or "").strip() or None,
                    transport_mode=(leg.get("TransportMode") or fi.get("TransportMode") or "").strip() or None,
                    pieces=leg.get("Pieces") if leg.get("Pieces") is not None else fi.get("Pieces"),
                    weight=f"{leg_wt} kg" if leg_wt else None,
                    vehicle=(fi.get("Vehicle") or leg.get("Vehicle") or "").strip() or None,
                    status=(leg.get("DEPTimeStatus") or leg.get("ARRTimeStatus") or "Confirmed"),
                )
            )

        # Include any flights present only in QuickTrackingGet
        for key, fi in flight_info_by_key.items():
            if key in seen_flights:
                continue
            fno, dep, arr = key
            if not fno:
                continue
            leg_wt = fi.get("Weight")
            flights.append(
                BRFlightLeg(
                    flight_no=fno,
                    origin=dep or origin,
                    destination=arr or destination,
                    segment=f"{dep or origin}-{arr or destination}",
                    departure_date=(fi.get("DepartureDate") or "").strip() or None,
                    departure_time=(fi.get("DepartureTime") or "").strip() or None,
                    arrival_date=(fi.get("ArrivalDate") or "").strip() or None,
                    arrival_time=(fi.get("ArrivalTime") or "").strip() or None,
                    flight_time=(fi.get("FlightTime") or "").strip() or None,
                    aircraft_type=(fi.get("AircraftType") or "").strip() or None,
                    flight_type=(fi.get("FlightType") or "").strip() or None,
                    transport_mode=(fi.get("TransportMode") or "").strip() or None,
                    pieces=fi.get("Pieces"),
                    weight=f"{leg_wt} kg" if leg_wt else None,
                    vehicle=(fi.get("Vehicle") or "").strip() or None,
                )
            )

        # Parse TextList milestones (newest-first in QUTR01DetailData)
        milestones: List[BRMilestone] = []
        text_list = [t for t in (d.get("TextList") or []) if isinstance(t, dict)]
        for idx, item in enumerate(text_list):
            code = str(item.get("Status") or "STATUS").strip().upper()
            status_label = EVENT_STATUS_MAP.get(code, code)
            loc = (item.get("Location") or "").strip().upper() or None
            ev_time = (item.get("EventTime") or "").strip() or None
            gmt_time = (item.get("GMTEventTime") or "").strip() or None
            fno = self._clean_flight_no(item.get("FlightNo")) or None
            ms_pcs = item.get("Pieces")
            ms_wt = item.get("Weight")

            desc_parts = [f"{status_label} ({code})"]
            if loc:
                desc_parts.append(f"at {loc}")
            if fno:
                desc_parts.append(f"Flight {fno}")

            milestones.append(
                BRMilestone(
                    status=status_label,
                    event_code=code,
                    code=code,
                    location=loc,
                    station=loc,
                    event_time=ev_time,
                    gmt_event_time=gmt_time,
                    timestamp=ev_time or gmt_time,
                    flight_no=fno,
                    departure_date=(item.get("DepartureDate") or "").strip() or None,
                    departure=(item.get("Departure") or "").strip() or None,
                    arrival=(item.get("Arrival") or "").strip() or None,
                    vehicle=(item.get("Vehicle") or "").strip() or None,
                    pieces=str(ms_pcs) if ms_pcs is not None else None,
                    weight=f"{ms_wt} kg" if ms_wt else None,
                    description=" — ".join(desc_parts),
                    is_latest=(idx == 0),
                )
            )

        # Parse CustomStatusList
        custom_statuses: List[BRCustomStatus] = []
        for cs in g.get("CustomStatusList") or []:
            if isinstance(cs, dict):
                custom_statuses.append(
                    BRCustomStatus(
                        station=(cs.get("Station") or cs.get("Location") or "").strip() or None,
                        status=(cs.get("Status") or "").strip() or None,
                        description=(cs.get("Description") or cs.get("StatusDesc") or "").strip() or None,
                        event_time=(cs.get("EventTime") or cs.get("DateTime") or "").strip() or None,
                    )
                )

        # Prefer TextList[0] when available (e.g., DLV is often newer than QuickTrackingGet.Status ARR)
        latest_ms = milestones[0] if milestones else None
        if latest_ms is not None:
            latest_status = latest_ms.status
            latest_station = latest_ms.location or destination
            latest_time = latest_ms.timestamp
            latest_activity = f"{latest_ms.event_code} at {latest_station}" + (
                f" — {latest_time}" if latest_time else ""
            )
        else:
            raw_code = str(g.get("Status") or "STATUS").strip().upper()
            latest_status = EVENT_STATUS_MAP.get(raw_code, raw_code)
            latest_station = destination
            latest_time = None
            latest_activity = (g.get("CurrentStatus") or latest_status).strip()

        overview = BROverview(
            awb=full_digits,
            formatted_awb=formatted_awb,
            origin=origin,
            destination=destination,
            origin_name=origin_name,
            destination_name=destination_name,
            route=f"{origin}-{destination}",
            pieces=pieces,
            gross_weight=gross_weight,
            product_name="General Air Cargo",
            status=latest_status,
            current_status=(g.get("CurrentStatus") or "").strip() or latest_activity,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=BR_INDEX_URL,
        )

        return BRTrackingResult(
            awb=full_digits,
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
            custom_statuses=custom_statuses,
        )

    async def track_async(self, awb_input: str) -> BRTrackingResult:
        _, serial, formatted_awb, full_digits = self.normalize_awb(awb_input)
        ua = random.choice(USER_AGENTS)
        client_kwargs: Dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout_sec),
            "follow_redirects": True,
        }
        if self.proxy:
            client_kwargs["proxy"] = self.proxy

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                await self._warm_up_session(client, ua)
                get_data = await self._fetch_quick_tracking_get(client, serial, ua)
                detail_data = await self._fetch_quick_tracking_detail(client, serial, ua)
                return self._merge_results(get_data, detail_data, formatted_awb, full_digits)
        except BRShipmentNotFoundError:
            raise
        except httpx.HTTPError as exc:
            raise BRTrackingError(
                f"EVA Air Cargo HTTP error for {formatted_awb}: {exc}"
            ) from exc

    def track(self, awb_input: str, headless: bool = True) -> BRTrackingResult:
        """
        Synchronous wrapper around track_async for compatibility with BulkCargoTracker and FastAPI.
        """
        try:
            asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, self.track_async(awb_input)).result()
        except RuntimeError:
            return asyncio.run(self.track_async(awb_input))
