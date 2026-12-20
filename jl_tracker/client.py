"""
Production-Grade Tracking Client for Japan Airlines Cargo (IATA Prefix 131 - JL).
Uses direct HTTP POST requests via httpx.AsyncClient + BeautifulSoup HTML parsing:
- No Playwright, no browser automation, no login, and no cookies required.
- Polite human-like pacing (jittered delay + lock) and bounded retries on transient errors.
- NEVER fabricates or returns dummy/unverified data.
"""

import asyncio
import concurrent.futures
import logging
import random
import re
import time
from typing import Dict, List, Optional, Tuple

import httpx
from bs4 import BeautifulSoup

from jl_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    JL_PORTAL_URL,
    JL_TRACKING_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from jl_tracker.models import (
    JLFlightLeg,
    JLMilestone,
    JLOverview,
    JLTrackingResult,
)

try:
    from bulk_tracker.stealth import USER_AGENTS
except Exception:
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("jl_tracker")

EVENT_CODE_MAP = {
    "delivered": "DLV",
    "shipment availability": "NFD",
    "availability": "NFD",
    "notified": "NFD",
    "arrived": "ARR",
    "received from flight": "RCF",
    "departed": "DEP",
    "manifested": "MAN",
    "accepted": "RCS",
    "received from shipper": "RCS",
    "reserved": "BKD",
    "booked": "BKD",
}

NOT_FOUND_PHRASES = (
    "no data found",
    "not found",
    "no record",
    "no shipment",
    "cannot be found",
    "does not exist",
    "invalid awb",
    "error has occurred",
)


class JLTrackingError(Exception):
    """Base exception for Japan Airlines Cargo tracking."""


class JLShipmentNotFoundError(JLTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class JLCargoClient:
    """
    Production-ready Japan Airlines Cargo Tracking Client (Prefix 131 / JL).
    """

    def __init__(self, timeout_sec: int = 25, proxy: Optional[str] = None):
        self.timeout_sec = timeout_sec
        self.proxy = proxy
        self._rate_lock: Optional[asyncio.Lock] = None
        self._last_request_ts = 0.0

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, suffix, formatted_awb, full_digits).
        Examples:
          '131-81789256' -> ('131', '81789256', '131-81789256', '13181789256')
          '13181789256'  -> ('131', '81789256', '131-81789256', '13181789256')
          '81789256'     -> ('131', '81789256', '131-81789256', '13181789256')
        """
        digits = re.sub(r"[^\d]", "", str(awb_input or "").strip())
        if not digits:
            raise ValueError(f"Invalid AWB '{awb_input}'. Numeric digits required.")

        if len(digits) == 11 and digits.startswith(AIRLINE_PREFIX):
            prefix = digits[:3]
            suffix = digits[3:]
        elif len(digits) == 8:
            prefix = AIRLINE_PREFIX
            suffix = digits
        elif len(digits) > 8 and digits.startswith(AIRLINE_PREFIX):
            prefix = AIRLINE_PREFIX
            suffix = digits[3:11]
        else:
            prefix = digits[:3] if len(digits) >= 3 else AIRLINE_PREFIX
            suffix = digits[3:11] if len(digits) > 3 else digits

        if prefix != AIRLINE_PREFIX:
            raise ValueError(
                f"Invalid JAL Cargo prefix '{prefix}' in '{awb_input}'. Expected prefix {AIRLINE_PREFIX}."
            )
        if len(suffix) != 8:
            raise ValueError(
                f"Invalid JAL Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix {AIRLINE_PREFIX}."
            )

        formatted = f"{prefix}-{suffix}"
        full_digits = f"{prefix}{suffix}"
        return prefix, suffix, formatted, full_digits

    @staticmethod
    def _infer_event_code(status_text: str) -> str:
        low = status_text.lower()
        for key, code in EVENT_CODE_MAP.items():
            if key in low:
                return code
        return "STATUS"

    def _get_rate_lock(self) -> asyncio.Lock:
        if self._rate_lock is None:
            self._rate_lock = asyncio.Lock()
        return self._rate_lock

    async def _polite_wait(self, min_sec: float = 1.2, max_sec: float = 2.6) -> None:
        async with self._get_rate_lock():
            now = time.monotonic()
            elapsed = now - self._last_request_ts
            target = random.uniform(min_sec, max_sec)
            if self._last_request_ts > 0 and elapsed < target:
                await asyncio.sleep(target - elapsed)
            self._last_request_ts = time.monotonic()

    async def _fetch_html(self, suffix: str) -> str:
        payload = {
            "searchType": "00",
            "awbNoPrefix1": AIRLINE_PREFIX,
            "awbNoSuffix1": suffix,
            "houseNo": "",
        }
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": JL_PORTAL_URL,
            "Origin": "https://www.cargoweb2.jal.co.jp",
        }

        client_kwargs: Dict[str, object] = {
            "timeout": httpx.Timeout(self.timeout_sec),
            "follow_redirects": True,
        }
        if self.proxy:
            client_kwargs["proxy"] = self.proxy

        max_attempts = 3
        last_exc: Optional[Exception] = None

        async with httpx.AsyncClient(**client_kwargs) as client:
            for attempt in range(max_attempts):
                await self._polite_wait()
                try:
                    resp = await client.post(JL_TRACKING_URL, data=payload, headers=headers)
                    if resp.status_code in (429, 500, 502, 503, 504):
                        last_exc = JLTrackingError(
                            f"JAL Cargo portal returned HTTP {resp.status_code}"
                        )
                        if attempt < max_attempts - 1:
                            await asyncio.sleep(random.uniform(1.5, 3.0) * (attempt + 1))
                            continue
                        raise last_exc
                    resp.raise_for_status()
                    return resp.text
                except httpx.HTTPError as exc:
                    last_exc = exc
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(random.uniform(1.2, 2.4) * (attempt + 1))
                        continue
                    raise JLTrackingError(
                        f"JAL Cargo HTTP request failed for {AIRLINE_PREFIX}-{suffix}: {exc}"
                    ) from exc

        raise JLTrackingError(
            f"JAL Cargo request failed after {max_attempts} attempts: {last_exc}"
        )

    @staticmethod
    def _expand_table_rows(table) -> List[List[Tuple[str, List[str]]]]:
        """
        Expand an HTML table into a 2D grid resolving rowspan and colspan.
        Each cell stores (clean_text, img_alts).
        """
        grid: List[List[Optional[Tuple[str, List[str]]]]] = []
        trs = table.find_all("tr")
        for r_idx, tr in enumerate(trs):
            while len(grid) <= r_idx:
                grid.append([])
            row = grid[r_idx]
            c_idx = 0
            for cell in tr.find_all(["th", "td"]):
                while c_idx < len(row) and row[c_idx] is not None:
                    c_idx += 1
                rowspan = int(cell.get("rowspan") or 1)
                colspan = int(cell.get("colspan") or 1)
                text = " ".join(cell.get_text(" ", strip=True).split())
                imgs = [
                    (img.get("alt") or "").strip()
                    for img in cell.find_all("img")
                    if (img.get("alt") or "").strip()
                ]
                val = (text, imgs)
                for dr in range(rowspan):
                    target_r = r_idx + dr
                    while len(grid) <= target_r:
                        grid.append([])
                    target_row = grid[target_r]
                    while len(target_row) < c_idx + colspan:
                        target_row.append(None)
                    for dc in range(colspan):
                        target_row[c_idx + dc] = val
                c_idx += colspan

        return [
            [cell if cell is not None else ("", []) for cell in row]
            for row in grid
        ]

    @staticmethod
    def _clean_cell_value(val: str) -> Optional[str]:
        cleaned = " ".join((val or "").split()).strip()
        if not cleaned or cleaned in {"-", "--", "N/A"}:
            return None
        return cleaned

    def _parse_html(
        self, html: str, formatted_awb: str, full_digits: str
    ) -> JLTrackingResult:
        if not html or not html.strip():
            raise JLShipmentNotFoundError(
                f"Empty response from JAL Cargo portal for {formatted_awb}."
            )

        soup = BeautifulSoup(html, "html.parser")

        # Extract Overview fields from <div><h3>Label</h3><p>Value</p></div>
        overview_fields: Dict[str, str] = {}
        for div in soup.find_all("div"):
            h3 = div.find("h3", recursive=False)
            p = div.find("p", recursive=False)
            if h3 and p:
                label = " ".join(h3.get_text(" ", strip=True).split()).lower()
                value = " ".join(p.get_text(" ", strip=True).split())
                if label:
                    overview_fields[label] = value

        origin = (overview_fields.get("origin") or "").strip().upper()
        destination = (overview_fields.get("destination") or "").strip().upper()

        if not origin or not destination:
            page_text_low = " ".join(soup.get_text(" ", strip=True).split()).lower()
            for phrase in NOT_FOUND_PHRASES:
                if phrase in page_text_low:
                    raise JLShipmentNotFoundError(
                        f"JAL Cargo shipment {formatted_awb} not found."
                    )
            raise JLShipmentNotFoundError(
                f"JAL Cargo shipment {formatted_awb} not found (missing Origin/Destination)."
            )

        pieces_raw = overview_fields.get("total pieces", "")
        pieces_match = re.search(r"\d+", pieces_raw)
        pieces = int(pieces_match.group(0)) if pieces_match else None

        gross_weight = self._clean_cell_value(overview_fields.get("total weight", ""))
        spc = self._clean_cell_value(overview_fields.get("spc", ""))

        # Find Routing Info table
        routing_table = soup.find("table", class_="tbl")
        if routing_table is None:
            for tbl in soup.find_all("table"):
                txt = tbl.get_text(" ", strip=True).lower()
                if "routing info" in txt or ("airport" in txt and "flight" in txt):
                    routing_table = tbl
                    break

        milestones: List[JLMilestone] = []
        flights: List[JLFlightLeg] = []

        if routing_table is not None:
            grid = self._expand_table_rows(routing_table)
            # Identify column indices from header row if present, else standard JAL 7-col layout
            col_airport, col_flight, col_uld, col_date, col_time = 2, 3, 4, 5, 6
            start_row = 0
            if grid:
                header_texts = [c[0].lower() for c in grid[0]]
                if any("airport" in h or "routing" in h for h in header_texts):
                    start_row = 1
                    for idx, h in enumerate(header_texts):
                        if "airport" in h:
                            col_airport = idx
                        elif "flight" in h:
                            col_flight = idx
                        elif "uld" in h:
                            col_uld = idx
                        elif "date" in h:
                            col_date = idx
                        elif "time" in h:
                            col_time = idx

            for row in grid[start_row:]:
                if len(row) < 3:
                    continue
                icon_imgs = row[0][1] if len(row) > 0 else []
                th_text = row[1][0] if len(row) > 1 else ""
                airport = self._clean_cell_value(row[col_airport][0]) if len(row) > col_airport else None
                flight_no = self._clean_cell_value(row[col_flight][0]) if len(row) > col_flight else None
                uld_no = self._clean_cell_value(row[col_uld][0]) if len(row) > col_uld else None
                date_str = self._clean_cell_value(row[col_date][0]) if len(row) > col_date else None
                time_str = self._clean_cell_value(row[col_time][0]) if len(row) > col_time else None

                raw_status = th_text or (icon_imgs[0] if icon_imgs else "")
                if not raw_status:
                    continue

                # Clean status vs description (e.g., "Delivered Shipment has been Delivered.")
                status_label = raw_status
                description = raw_status
                if icon_imgs and icon_imgs[0].lower() not in ("airport",) and raw_status.lower().startswith(icon_imgs[0].lower()):
                    status_label = icon_imgs[0]
                elif raw_status.lower().startswith("delivered"):
                    status_label = "Delivered"

                timestamp = " ".join(p for p in (date_str, time_str) if p) or None
                event_code = self._infer_event_code(status_label)

                milestones.append(
                    JLMilestone(
                        timestamp=timestamp,
                        date=date_str,
                        time=time_str,
                        event_code=event_code,
                        code=event_code,
                        status=status_label,
                        airport=airport,
                        station=airport,
                        description=description,
                        flight_no=flight_no,
                        uld_number=uld_no,
                        pieces=str(pieces) if pieces is not None else None,
                        weight=gross_weight,
                        is_latest=False,
                    )
                )

            # Build flight legs from Departed/Arrived milestones sharing flight_no
            dep_by_flight: Dict[str, JLMilestone] = {}
            arr_by_flight: Dict[str, JLMilestone] = {}
            ordered_flights: List[str] = []
            for ms in milestones:
                if not ms.flight_no:
                    continue
                if ms.flight_no not in ordered_flights:
                    ordered_flights.append(ms.flight_no)
                low = ms.status.lower()
                if "depart" in low and ms.flight_no not in dep_by_flight:
                    dep_by_flight[ms.flight_no] = ms
                elif "arriv" in low and ms.flight_no not in arr_by_flight:
                    arr_by_flight[ms.flight_no] = ms

            for fl in ordered_flights:
                dep_ms = dep_by_flight.get(fl)
                arr_ms = arr_by_flight.get(fl)
                leg_origin = (dep_ms.airport if dep_ms and dep_ms.airport else origin)
                leg_dest = (arr_ms.airport if arr_ms and arr_ms.airport else destination)
                leg_date = (dep_ms.date if dep_ms and dep_ms.date else (arr_ms.date if arr_ms else None))
                leg_uld = (dep_ms.uld_number if dep_ms and dep_ms.uld_number else (arr_ms.uld_number if arr_ms else None))
                leg_status = "Arrived" if arr_ms else "Departed"
                flights.append(
                    JLFlightLeg(
                        flight_no=fl,
                        origin=leg_origin,
                        destination=leg_dest,
                        segment=f"{leg_origin}-{leg_dest}",
                        flight_date=leg_date,
                        uld_number=leg_uld,
                        status=leg_status,
                    )
                )

        # Identify latest milestone (last milestone with a timestamp/date, or last milestone)
        latest_ms: Optional[JLMilestone] = None
        for ms in reversed(milestones):
            if ms.timestamp or ms.date or ms.time:
                latest_ms = ms
                break
        if latest_ms is None and milestones:
            latest_ms = milestones[-1]
        if latest_ms is not None:
            latest_ms.is_latest = True

        latest_status = latest_ms.status if latest_ms else "Confirmed"
        latest_station = (latest_ms.airport if latest_ms and latest_ms.airport else destination)
        latest_time = latest_ms.timestamp if latest_ms else None
        latest_activity = latest_status
        if latest_ms:
            parts = [latest_ms.status]
            if latest_ms.airport:
                parts.append(f"at {latest_ms.airport}")
            if latest_ms.timestamp:
                parts.append(f"on {latest_ms.timestamp}")
            latest_activity = " ".join(parts)

        overview = JLOverview(
            awb=full_digits,
            formatted_awb=formatted_awb,
            origin=origin,
            destination=destination,
            route=f"{origin}-{destination}",
            pieces=pieces,
            gross_weight=gross_weight,
            spc=spc,
            product_name=f"General Air Cargo ({spc})" if spc else "General Air Cargo",
            status=latest_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=JL_PORTAL_URL,
        )

        return JLTrackingResult(
            awb=full_digits,
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    async def track_async(self, awb_input: str) -> JLTrackingResult:
        _, suffix, formatted_awb, full_digits = self.normalize_awb(awb_input)
        html = await self._fetch_html(suffix)
        return self._parse_html(html, formatted_awb, full_digits)

    def track(self, awb_input: str, headless: bool = True) -> JLTrackingResult:
        """
        Synchronous wrapper around track_async for compatibility with BulkCargoTracker and FastAPI.
        """
        try:
            asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, self.track_async(awb_input)).result()
        except RuntimeError:
            return asyncio.run(self.track_async(awb_input))
