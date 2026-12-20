"""
Production-Grade Tracking Client for Flydubai Cargo (IATA Prefix 141 - FZ).
Uses direct HTTP API calls via httpx.AsyncClient with automatic OAuth guest token
management (JWT exp decoding + 60s safety buffer + asyncio.Lock + 401/invalid_token retry),
human-like request pacing, and 2-step summary + full booking detail retrieval.
NEVER hardcodes tokens and NEVER fabricates dummy data.
"""

import asyncio
import base64
import concurrent.futures
import json
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from fz_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    FZ_APP_ID,
    FZ_BASE_URL,
    FZ_GUEST_BASIC_AUTH,
    FZ_ORDER_DETAIL_API_URL,
    FZ_SEARCH_API_URL,
    FZ_TOKEN_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from fz_tracker.models import (
    FZFlightLeg,
    FZMilestone,
    FZOverview,
    FZTrackingResult,
)

try:
    from bulk_tracker.stealth import USER_AGENTS
except Exception:
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("fz_tracker")


class FZTrackingError(Exception):
    """Base exception for Flydubai Cargo tracking."""


class FZShipmentNotFoundError(FZTrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class FZCargoClient:
    """
    Production-ready Flydubai Cargo Tracking Client (Prefix 141 / FZ).
    """

    def __init__(self, timeout_sec: float = 25.0, proxy: Optional[str] = None):
        self.timeout_sec = timeout_sec
        self.proxy = proxy
        self._token: Optional[str] = None
        self._token_exp: float = 0.0
        self._token_lock: Optional[asyncio.Lock] = None
        self._last_request_ts: float = 0.0

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, serial, formatted, full_digits).
        e.g. '141-53801451' or '53801451' -> ('141', '53801451', '141-53801451', '14153801451')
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
                f"Invalid Flydubai Cargo AWB '{awb_input}'. Expected 8-digit serial after prefix 141."
            )

        formatted = f"{prefix}-{serial}"
        full_digits = f"{prefix}{serial}"
        return prefix, serial, formatted, full_digits

    @staticmethod
    def _decode_jwt_exp(token: str) -> float:
        try:
            parts = token.split(".")
            if len(parts) < 2:
                return 0.0
            payload_b64 = parts[1]
            padding = "=" * (-len(payload_b64) % 4)
            decoded = base64.urlsafe_b64decode(payload_b64 + padding)
            payload = json.loads(decoded.decode("utf-8"))
            return float(payload.get("exp") or 0.0)
        except Exception:
            return 0.0

    def _base_headers(self) -> Dict[str, str]:
        return {
            "app-id": FZ_APP_ID,
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://prdonofz.accelya.io",
            "Referer": FZ_BASE_URL,
            "User-Agent": random.choice(USER_AGENTS),
        }

    async def _polite_wait(self, min_sec: float = 1.0, max_sec: float = 2.2) -> None:
        now = time.time()
        elapsed = now - self._last_request_ts
        target = random.uniform(min_sec, max_sec)
        if self._last_request_ts > 0 and elapsed < target:
            await asyncio.sleep(target - elapsed)
        self._last_request_ts = time.time()

    async def _fetch_guest_token(self, client: httpx.AsyncClient) -> str:
        url = f"{FZ_TOKEN_URL}&_time={int(time.time() * 1000)}"
        headers = {
            **self._base_headers(),
            "Authorization": FZ_GUEST_BASIC_AUTH,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        resp = await client.post(
            url,
            headers=headers,
            content="tenant=FZ&client_id=mercator&client_secret=",
        )
        resp.raise_for_status()
        body = resp.json()
        token = body.get("access_token")
        if not token:
            raise FZTrackingError("Flydubai guest OAuth response did not include access_token.")
        exp = self._decode_jwt_exp(token)
        if exp <= 0:
            expires_in = float(body.get("expires_in") or 1800)
            exp = time.time() + expires_in
        self._token = token
        self._token_exp = exp
        return token

    async def _get_valid_token(self, client: httpx.AsyncClient, force_refresh: bool = False) -> str:
        if self._token_lock is None:
            self._token_lock = asyncio.Lock()
        async with self._token_lock:
            now = time.time()
            if not force_refresh and self._token and now < (self._token_exp - 60.0):
                return self._token
            return await self._fetch_guest_token(client)

    @staticmethod
    def _is_invalid_token_response(resp: httpx.Response) -> bool:
        if resp.status_code == 401:
            return True
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("error") == "invalid_token":
                return True
        except Exception:
            pass
        return False

    async def _post_search(self, client: httpx.AsyncClient, full_digits: str) -> Dict[str, Any]:
        payload = {
            "orderFilter": {
                "airCapacity": {
                    "documentNumbers": [full_digits],
                    "includeItinerary": False,
                }
            },
            "pageRequest": {"page": 1, "pageSize": 10},
        }
        for attempt in range(2):
            token = await self._get_valid_token(client, force_refresh=(attempt > 0))
            headers = {
                **self._base_headers(),
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            resp = await client.post(FZ_SEARCH_API_URL, headers=headers, json=payload)
            if self._is_invalid_token_response(resp) and attempt == 0:
                logger.info("Flydubai token expired/invalid on search; refreshing once.")
                continue
            resp.raise_for_status()
            return resp.json()
        raise FZTrackingError("Flydubai search failed after token refresh.")

    async def _get_order_detail(self, client: httpx.AsyncClient, booking_ref: str) -> Optional[Dict[str, Any]]:
        url = FZ_ORDER_DETAIL_API_URL.format(booking_ref=booking_ref)
        for attempt in range(2):
            token = await self._get_valid_token(client, force_refresh=(attempt > 0))
            headers = {
                **self._base_headers(),
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            resp = await client.get(url, headers=headers)
            if self._is_invalid_token_response(resp) and attempt == 0:
                logger.info("Flydubai token expired/invalid on detail; refreshing once.")
                continue
            if resp.status_code >= 400:
                return None
            return resp.json()
        return None

    def _parse_orders(
        self,
        summary_json: Dict[str, Any],
        detail_json: Optional[Dict[str, Any]],
        formatted_awb: str,
        full_digits: str,
    ) -> FZTrackingResult:
        s_data = summary_json.get("data") or {}
        s_orders = s_data.get("order") or []
        if not s_orders or s_data.get("totalElements") == 0:
            raise FZShipmentNotFoundError(
                f"No tracking information found for Flydubai Cargo AWB {formatted_awb}."
            )

        s_oi = (s_orders[0].get("orderItems") or {}).get("orderItem", [{}])[0]
        d_oi = None
        if detail_json:
            d_items = ((detail_json.get("data") or {}).get("orderItems") or {}).get("orderItem") or []
            if d_items:
                d_oi = d_items[0]

        # Prefer detail orderItem when available, fall back to summary
        oi = d_oi or s_oi
        ac = (oi.get("productInfo") or {}).get("airCapacity") or (s_oi.get("productInfo") or {}).get("airCapacity") or {}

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

        goods_desc = cargo_info.get("goodsDescription")
        product_name = str(((ac.get("product") or {}).get("product") or {}).get("description") or "General Cargo")
        booking_ref = (
            (oi.get("reference") or {}).get("bookingReferenceNumber")
            or cargo_info.get("cargoReference")
            or (s_oi.get("reference") or {}).get("bookingReferenceNumber")
        )

        # Combine milestones: prefer detail if it has at least as many as summary
        d_ms = ((d_oi or {}).get("fulfillmentInfo") or {}).get("serviceInfo", {}).get("milestone") or []
        s_ms = (s_oi.get("fulfillmentInfo") or {}).get("serviceInfo", {}).get("milestone") or []
        raw_milestones = d_ms if len(d_ms) >= len(s_ms) else s_ms

        milestones: List[FZMilestone] = []
        flights_map: Dict[str, FZFlightLeg] = {}

        for idx, m in enumerate(raw_milestones):
            code_obj = m.get("code") or {}
            ev_code = str(code_obj.get("code") or "STATUS").strip()
            ev_desc = str(code_obj.get("description") or ev_code).strip()
            station = str((m.get("station") or {}).get("code") or "").strip() or None
            ts = (m.get("statusDate") or {}).get("achieved")

            s_data_m = m.get("statusData") or {}
            itin = s_data_m.get("itinerary") or {}
            t_info = itin.get("transportInfo") or {}
            carrier = str(t_info.get("carrier") or "").strip()
            flt_num = str(t_info.get("number") or "").strip()
            flight_no = f"{carrier}{flt_num}" if (carrier and flt_num) else None

            if not flight_no:
                fl_m = re.search(r"\b([A-Z]{2})-?(\d{3,4})\b", ev_desc)
                if fl_m:
                    flight_no = f"{fl_m.group(1)}{fl_m.group(2)}"

            if flight_no and flight_no not in flights_map:
                b_pt = str((itin.get("boardPoint") or {}).get("code") or station or origin).strip()
                o_pt = str((itin.get("offPoint") or {}).get("code") or destination).strip()
                dep_dt = (itin.get("departureDateTimeLocal") or {}).get("schedule") or ts
                arr_dt = (itin.get("arrivalDateTimeLocal") or {}).get("schedule")
                flights_map[flight_no] = FZFlightLeg(
                    flight_no=flight_no,
                    origin=b_pt,
                    destination=o_pt,
                    segment=f"{b_pt} -> {o_pt}",
                    flight_date=dep_dt[:10] if dep_dt else None,
                    departure_time=dep_dt,
                    arrival_time=arr_dt,
                    status="Completed" if ev_code in ("ARR", "RCF", "DLV") else "Confirmed",
                )

            qty_m = s_data_m.get("quantity") or {}
            m_pcs = qty_m.get("piece")
            m_wt_obj = qty_m.get("weight") or {}
            m_wt = m_wt_obj.get("value")
            m_wt_unit = str((m_wt_obj.get("unit") or {}).get("code") or "K")

            milestones.append(
                FZMilestone(
                    timestamp=ts,
                    event_code=ev_code,
                    code=ev_code,
                    status=ev_desc,
                    station=station,
                    description=ev_desc,
                    flight_no=flight_no,
                    pieces=str(m_pcs) if m_pcs is not None else None,
                    weight=f"{m_wt} {m_wt_unit}" if m_wt is not None else None,
                    is_latest=bool(m.get("latestMilestone")) or (idx == 0),
                )
            )

        flights = list(reversed(list(flights_map.values())))
        latest_m = milestones[0] if milestones else None
        latest_activity = latest_m.status if latest_m else "Tracking Retrieved"
        latest_station = latest_m.station if latest_m else destination
        latest_time = latest_m.timestamp if latest_m else None
        overall_status = (
            "Delivered"
            if (latest_m and (latest_m.code == "DLV" or "delivered" in latest_activity.lower()))
            else latest_activity
        )

        overview = FZOverview(
            awb=full_digits,
            formatted_awb=formatted_awb,
            booking_ref=str(booking_ref) if booking_ref else None,
            origin=origin,
            origin_name=origin_name,
            destination=destination,
            destination_name=destination_name,
            route=route,
            pieces=pieces_int,
            gross_weight=gross_weight,
            volume=volume,
            goods_description=goods_desc,
            product_name=product_name,
            status=overall_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=f"{FZ_BASE_URL}#/shipments/list?type=D&values={full_digits}",
        )

        return FZTrackingResult(
            awb=full_digits,
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=flights,
            milestones=milestones,
        )

    async def track_async(self, awb_input: str) -> FZTrackingResult:
        """
        Async entry point: tracks Flydubai Cargo shipment via direct httpx API calls.
        """
        _, _, formatted_awb, full_digits = self.normalize_awb(awb_input)
        logger.info(f"Initiating Flydubai Cargo direct API tracking for {formatted_awb}")

        client_kwargs: Dict[str, Any] = {"timeout": self.timeout_sec}
        if self.proxy:
            client_kwargs["proxy"] = self.proxy

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                await self._polite_wait(1.0, 2.0)
                summary_json = await self._post_search(client, full_digits)

                s_orders = (summary_json.get("data") or {}).get("order") or []
                if not s_orders or (summary_json.get("data") or {}).get("totalElements") == 0:
                    raise FZShipmentNotFoundError(
                        f"No tracking information found for Flydubai Cargo AWB {formatted_awb}."
                    )

                s_oi = (s_orders[0].get("orderItems") or {}).get("orderItem", [{}])[0]
                booking_ref = (
                    (s_oi.get("reference") or {}).get("bookingReferenceNumber")
                    or ((s_oi.get("productInfo") or {}).get("airCapacity") or {})
                    .get("cargoInfo", {})
                    .get("cargoReference")
                )

                detail_json: Optional[Dict[str, Any]] = None
                if booking_ref:
                    await self._polite_wait(0.8, 1.5)
                    try:
                        detail_json = await self._get_order_detail(client, str(booking_ref))
                    except Exception as det_err:
                        logger.warning(f"Flydubai detail call failed for {booking_ref} ({det_err}); using summary.")

                return self._parse_orders(summary_json, detail_json, formatted_awb, full_digits)
        except FZShipmentNotFoundError:
            raise
        except httpx.HTTPError as exc:
            raise FZTrackingError(f"Flydubai Cargo API error for {formatted_awb}: {exc}") from exc

    def track(self, awb_input: str, headless: bool = True) -> FZTrackingResult:
        """
        Synchronous wrapper around track_async for compatibility with BulkCargoTracker and FastAPI.
        """
        try:
            asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, self.track_async(awb_input)).result()
        except RuntimeError:
            return asyncio.run(self.track_async(awb_input))
