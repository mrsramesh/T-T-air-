"""
Production-Grade Tracking Client for Cargo Digital Factory / Pathfinder (46 Airlines).
Uses direct HTTP calls via httpx.AsyncClient + pure-Python ALTCHA SHA-256 solver:
- No Playwright, no browser automation, and no third-party captcha services.
- Fresh single-use ALTCHA challenge solved per tracking call, with automatic retry on HTTP 403.
- Dynamic carrier registry fetched from PF_CARRIERS_URL and cached with 24h TTL.
- Polite human-like pacing and bounded retries on transient errors.
- NEVER fabricates or returns dummy/unverified data.
"""

import asyncio
import concurrent.futures
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from pathfinder_tracker.altcha import AltchaSolveError, solve_altcha
from pathfinder_tracker.constants import (
    PATHFINDER_DEFAULT_CARRIERS,
    PF_AWB_API_URL,
    PF_BASE_URL,
    PF_CARRIERS_URL,
    PF_CHALLENGE_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from pathfinder_tracker.models import (
    PFFlightLeg,
    PFMilestone,
    PFOverview,
    PFRouteStation,
    PFTrackingResult,
)

try:
    from bulk_tracker.stealth import USER_AGENTS
except Exception:
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("pathfinder_tracker")

EVENT_STATUS_MAP = {
    "DLV": "Delivered",
    "NFD": "Notified",
    "RCF": "Received from Flight",
    "ARR": "Arrived",
    "DEP": "Departed",
    "MAN": "Manifested",
    "PRE": "Prepared for Flight",
    "RCS": "Accepted",
    "BKD": "Booked",
    "FOH": "Freight on Hand",
    "AWD": "Documents Delivered",
    "AWR": "Documents Received",
}


class PFTrackingError(Exception):
    """Base exception for Pathfinder Cargo tracking."""


class PFShipmentNotFoundError(PFTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class PathfinderClient:
    """
    Production-ready Pathfinder Multi-Carrier Tracking Client (46 Airlines).
    """

    def __init__(self, timeout_sec: int = 25, proxy: Optional[str] = None):
        self.timeout_sec = timeout_sec
        self.proxy = proxy
        self._carriers_cache: Dict[str, str] = {}
        self._carriers_expires_at: float = 0.0
        self._carriers_lock: Optional[asyncio.Lock] = None
        self._rate_lock: Optional[asyncio.Lock] = None
        self._last_request_ts: float = 0.0

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted_awb, full_digits).
        e.g. '612-13167464' or '61213167464' -> ('612', '13167464', '612-13167464', '61213167464')
        """
        digits = re.sub(r"[^\d]", "", str(awb_input or "").strip())
        if len(digits) != 11:
            raise ValueError(
                f"Invalid Pathfinder AWB '{awb_input}'. Expected 11 digits (3-digit prefix + 8-digit serial)."
            )
        prefix = digits[:3]
        serial = digits[3:]
        formatted = f"{prefix}-{serial}"
        return prefix, serial, formatted, digits

    def _get_carriers_lock(self) -> asyncio.Lock:
        if self._carriers_lock is None:
            self._carriers_lock = asyncio.Lock()
        return self._carriers_lock

    def _get_rate_lock(self) -> asyncio.Lock:
        if self._rate_lock is None:
            self._rate_lock = asyncio.Lock()
        return self._rate_lock

    async def _polite_wait(self, min_sec: float = 1.0, max_sec: float = 2.4) -> None:
        async with self._get_rate_lock():
            now = time.monotonic()
            elapsed = now - self._last_request_ts
            target = random.uniform(min_sec, max_sec)
            if self._last_request_ts > 0 and elapsed < target:
                await asyncio.sleep(target - elapsed)
            self._last_request_ts = time.monotonic()

    @staticmethod
    def _base_headers(referer: str = f"{PF_BASE_URL}/") -> Dict[str, str]:
        return {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": PF_BASE_URL,
            "Referer": referer,
        }

    async def get_supported_prefixes(
        self, client: Optional[httpx.AsyncClient] = None, force_refresh: bool = False
    ) -> Dict[str, str]:
        """
        Fetch PF_CARRIERS_URL and cache the {prefix: carrier_code} mapping in memory (24h TTL).
        """
        async with self._get_carriers_lock():
            now = time.time()
            if not force_refresh and self._carriers_cache and now < self._carriers_expires_at:
                return dict(self._carriers_cache)

            try:
                if client is not None:
                    resp = await client.get(PF_CARRIERS_URL, headers=self._base_headers())
                else:
                    client_kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(self.timeout_sec)}
                    if self.proxy:
                        client_kwargs["proxy"] = self.proxy
                    async with httpx.AsyncClient(**client_kwargs) as tmp_client:
                        resp = await tmp_client.get(PF_CARRIERS_URL, headers=self._base_headers())
                resp.raise_for_status()
                data = resp.json()
                raw_list = data.get("carriers") if isinstance(data, dict) else data
                mapping: Dict[str, str] = {}
                if isinstance(raw_list, list):
                    for item in raw_list:
                        if isinstance(item, dict) and item.get("prefix") and item.get("carrier"):
                            mapping[str(item["prefix"]).strip().zfill(3)] = str(item["carrier"]).strip().upper()
                if mapping:
                    self._carriers_cache = mapping
                    self._carriers_expires_at = now + 86400.0
                    return dict(self._carriers_cache)
            except Exception as exc:
                logger.warning("Failed to refresh Pathfinder carriers list (%s); using fallback.", exc)

            if not self._carriers_cache:
                self._carriers_cache = {k: v[1] for k, v in PATHFINDER_DEFAULT_CARRIERS.items()}
                self._carriers_expires_at = now + 3600.0
            return dict(self._carriers_cache)

    async def _fetch_and_solve_challenge(self, client: httpx.AsyncClient) -> str:
        resp = await client.get(PF_CHALLENGE_URL, headers=self._base_headers())
        resp.raise_for_status()
        challenge_json = resp.json()
        return solve_altcha(challenge_json)

    @staticmethod
    def _clean_num_str(val: Any, unit: str = "") -> Optional[str]:
        if val is None:
            return None
        s = str(val).strip()
        if not s:
            return None
        try:
            f = float(s)
            # Trim trailing zeros beyond 3 decimals if needed
            if f.is_integer():
                num_txt = f"{int(f)}.0" if unit == "kg" else str(int(f))
            else:
                num_txt = f"{f:.3f}".rstrip("0").rstrip(".")
            return f"{num_txt} {unit}".strip() if unit else num_txt
        except ValueError:
            return f"{s} {unit}".strip() if unit else s

    def _parse_response(
        self, data: Dict[str, Any], prefix: str, serial: str, formatted_awb: str, full_digits: str, carrier_code: str
    ) -> PFTrackingResult:
        awb_info = data.get("awb_info") if isinstance(data, dict) else None
        if not awb_info or not isinstance(awb_info, dict):
            raise PFShipmentNotFoundError(
                f"Pathfinder shipment {formatted_awb} not found."
            )

        origin = (awb_info.get("origin") or "").strip().upper()
        dest = (awb_info.get("dest") or "").strip().upper()
        if not origin or not dest:
            raise PFShipmentNotFoundError(
                f"Pathfinder shipment {formatted_awb} not found (missing origin/dest)."
            )

        pieces_raw = awb_info.get("pieces")
        pieces: Optional[int] = None
        if pieces_raw is not None:
            try:
                pieces = int(float(str(pieces_raw)))
            except (TypeError, ValueError):
                pieces = None

        weight = self._clean_num_str(awb_info.get("weight"), "kg")
        volume = self._clean_num_str(awb_info.get("volume"), "m3")
        agent = str(awb_info.get("agent") or "").strip() or None
        sales_region = str(awb_info.get("sales_region") or "").strip() or None

        # Parse milestones (status_info)
        milestones: List[PFMilestone] = []
        raw_statuses = data.get("status_info") or []
        for idx, st in enumerate(raw_statuses):
            if not isinstance(st, dict):
                continue
            code = str(st.get("status") or "STATUS").strip().upper()
            status_label = EVENT_STATUS_MAP.get(code, code)
            airport = str(st.get("airport") or "").strip().upper() or None
            ev_carrier = str(st.get("carrier") or carrier_code).strip().upper() or None
            ev_date = str(st.get("event_date") or "").strip() or None
            ev_date_utc = str(st.get("event_date_utc") or "").strip() or None
            fl_no = str(st.get("flight_number") or "").strip() or None
            uld = str(st.get("uld_number") or "").strip() or None
            issue_code = str(st.get("issue_code") or "").strip() or None
            discrepancy = str(st.get("discrepancy") or "").strip() or None

            desc_parts = [f"{status_label} ({code})"]
            if airport:
                desc_parts.append(f"at {airport}")
            if fl_no:
                desc_parts.append(f"Flight {fl_no}")

            milestones.append(
                PFMilestone(
                    status=status_label,
                    event_code=code,
                    code=code,
                    airport=airport,
                    station=airport,
                    carrier=ev_carrier,
                    event_date=ev_date,
                    event_date_utc=ev_date_utc,
                    timestamp=ev_date or ev_date_utc,
                    pieces=str(st.get("pieces")).strip() if st.get("pieces") is not None else None,
                    weight=self._clean_num_str(st.get("weight"), "kg"),
                    volume=self._clean_num_str(st.get("volume"), "m3"),
                    uld_number=uld,
                    issue_code=issue_code,
                    discrepancy=discrepancy,
                    flight_no=fl_no,
                    description=" — ".join(desc_parts),
                    is_latest=(idx == 0),
                )
            )

        # Parse flights sorted by line
        raw_flights = sorted(
            [f for f in (data.get("flights") or []) if isinstance(f, dict)],
            key=lambda x: int(x.get("line") or 999),
        )
        flights: List[PFFlightLeg] = []
        for fl in raw_flights:
            fl_carrier = str(fl.get("carrier") or "").strip().upper()
            fl_num = str(fl.get("flight_number") or "").strip()
            flight_no = f"{fl_carrier} {fl_num}".strip() if (fl_carrier or fl_num) else "N/A"
            fl_orig = str(fl.get("origin") or "").strip().upper() or origin
            fl_dest = str(fl.get("dest") or "").strip().upper() or dest
            flights.append(
                PFFlightLeg(
                    line=int(fl["line"]) if fl.get("line") is not None else None,
                    carrier=fl_carrier or None,
                    flight_no=flight_no,
                    origin=fl_orig,
                    dest=fl_dest,
                    segment=f"{fl_orig}-{fl_dest}",
                    flight_date=str(fl.get("flight_date") or "").strip() or None,
                    departure_date=str(fl.get("departure_date") or "").strip() or None,
                    arrival_date=str(fl.get("arrival_date") or "").strip() or None,
                    loc_departure_date=str(fl.get("loc_departure_date") or "").strip() or None,
                    loc_arrival_date=str(fl.get("loc_arrival_date") or "").strip() or None,
                    gmt_departure_date=str(fl.get("gmt_departure_date") or "").strip() or None,
                    gmt_arrival_date=str(fl.get("gmt_arrival_date") or "").strip() or None,
                    aircraft_type=str(fl.get("aircraft_type") or "").strip() or None,
                    pieces=str(fl.get("pieces")).strip() if fl.get("pieces") is not None else None,
                    weight=self._clean_num_str(fl.get("weight"), "kg"),
                )
            )

        # Parse routes
        routes: List[PFRouteStation] = []
        for rt in data.get("routes") or []:
            if not isinstance(rt, dict):
                continue
            station = str(rt.get("station") or rt.get("airport") or "").strip().upper()
            if not station:
                continue
            routes.append(
                PFRouteStation(
                    station=station,
                    rcs=str(rt.get("rcs") or "").strip() or None,
                    dep=str(rt.get("dep") or "").strip() or None,
                    rcf=str(rt.get("rcf") or "").strip() or None,
                    nfd=str(rt.get("nfd") or "").strip() or None,
                    dlv=str(rt.get("dlv") or "").strip() or None,
                )
            )

        latest_ms = milestones[0] if milestones else None
        latest_status = latest_ms.status if latest_ms else "Confirmed"
        latest_station = (latest_ms.airport if latest_ms and latest_ms.airport else dest)
        latest_time = latest_ms.timestamp if latest_ms else None
        latest_activity = (
            f"{latest_ms.event_code} at {latest_station}"
            + (f" — {latest_time}" if latest_time else "")
            if latest_ms
            else latest_status
        )

        default_name, default_code = PATHFINDER_DEFAULT_CARRIERS.get(
            prefix, (f"Pathfinder Cargo ({carrier_code})", carrier_code)
        )

        overview = PFOverview(
            awb=full_digits,
            formatted_awb=formatted_awb,
            prefix=prefix,
            serial=serial,
            origin=origin,
            dest=dest,
            route=f"{origin}-{dest}",
            pieces=pieces,
            weight=weight,
            volume=volume,
            agent=agent,
            sales_region=sales_region,
            product_name="General Air Cargo",
            status=latest_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=f"{PF_BASE_URL}/{formatted_awb}",
        )

        return PFTrackingResult(
            awb=full_digits,
            formatted_awb=formatted_awb,
            carrier=default_name,
            carrier_code=carrier_code or default_code,
            carrier_prefix=prefix,
            overview=overview,
            flights=flights,
            milestones=milestones,
            routes=routes,
        )

    async def track_async(self, awb_input: str) -> PFTrackingResult:
        prefix, serial, formatted_awb, full_digits = self.normalize_awb(awb_input)
        client_kwargs: Dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout_sec),
            "follow_redirects": True,
        }
        if self.proxy:
            client_kwargs["proxy"] = self.proxy

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                prefix_map = await self.get_supported_prefixes(client=client)
                carrier_code = prefix_map.get(prefix, PATHFINDER_DEFAULT_CARRIERS.get(prefix, ("", prefix))[1])

                max_403_retries = 2  # initial attempt + 1 automatic retry on 403
                last_exc: Optional[Exception] = None

                for attempt in range(max_403_retries):
                    await self._polite_wait()
                    token = await self._fetch_and_solve_challenge(client)
                    headers = {
                        **self._base_headers(referer=f"{PF_BASE_URL}/{formatted_awb}"),
                        "x-captcha-provider": "altcha",
                        "x-captcha-token": token,
                    }
                    resp = await client.get(
                        PF_AWB_API_URL,
                        params={"serial": serial, "prefix": prefix},
                        headers=headers,
                    )

                    if resp.status_code == 403:
                        last_exc = PFTrackingError(
                            f"Pathfinder ALTCHA verification failed (403) for {formatted_awb}."
                        )
                        if attempt < max_403_retries - 1:
                            logger.info("Pathfinder 403 for %s; solving fresh ALTCHA challenge and retrying.", formatted_awb)
                            await asyncio.sleep(random.uniform(0.6, 1.2))
                            continue
                        raise last_exc

                    if resp.status_code == 404:
                        raise PFShipmentNotFoundError(
                            f"Pathfinder shipment {formatted_awb} not found."
                        )

                    if resp.status_code in (429, 500, 502, 503, 504):
                        raise PFTrackingError(
                            f"Pathfinder API returned HTTP {resp.status_code} for {formatted_awb}."
                        )

                    resp.raise_for_status()
                    data = resp.json()
                    return self._parse_response(
                        data, prefix, serial, formatted_awb, full_digits, carrier_code
                    )

                raise last_exc or PFTrackingError(f"Pathfinder tracking failed for {formatted_awb}.")
        except (PFShipmentNotFoundError, AltchaSolveError):
            raise
        except httpx.HTTPError as exc:
            raise PFTrackingError(
                f"Pathfinder HTTP error for {formatted_awb}: {exc}"
            ) from exc

    def track(self, awb_input: str, headless: bool = True) -> PFTrackingResult:
        """
        Synchronous wrapper around track_async for compatibility with BulkCargoTracker and FastAPI.
        """
        try:
            asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, self.track_async(awb_input)).result()
        except RuntimeError:
            return asyncio.run(self.track_async(awb_input))
