"""
Production-Grade Tracking Client for China Airlines Cargo (IATA Prefix 297 - CI).
Uses direct GraphQL HTTP POST requests via httpx.AsyncClient:
- No Playwright, no browser automation, and no HTML scraping.
- Automatic anonymous JWT cookie management (ICO-NEO-PORTAL-Authorization) via
  GET CI_PORTAL_URL + loginAsAnonymousUser mutation, cached with JWT exp - 60s buffer.
- Polite human-like pacing and bounded retries on transient errors / auth expiry.
- NEVER fabricates or returns dummy/unverified data.
"""

import asyncio
import base64
import concurrent.futures
import json
import logging
import random
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ci_tracker.constants import (
    AIRLINE_CODE,
    AIRLINE_NAME,
    AIRLINE_PREFIX,
    CI_AUTH_COOKIE_NAME,
    CI_GRAPHQL_URL,
    CI_ORIGIN,
    CI_PORTAL_URL,
    TRACK_TRACE_AIRCARGO_URL,
)
from ci_tracker.models import (
    CIFlightLeg,
    CIMilestone,
    CIOverview,
    CITrackingResult,
)

try:
    from bulk_tracker.stealth import USER_AGENTS
except Exception:
    USER_AGENTS = [
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ]

logger = logging.getLogger("ci_tracker")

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
    "AWD": "Documents Delivered",
    "AWR": "Documents Received",
    "FOH": "Freight on Hand",
}

LOGIN_ANONYMOUS_MUTATION = """
mutation loginAsAnonymousUser {
    loginAsAnonymousUser {
        security {
            id_token
            exp
        }
        loginProfile {
            company_code
            airport_code
        }
    }
}
"""

GET_SHIPMENTS_BY_AWBS_QUERY = """
fragment ShipmentFragment on TrackingItem {
    awb_number
    pieces
    stated_weight
    stated_volume
    special_handling_code
    product_name
    shipment_description
    origin_airport_code
    destination_airport_code
    milestones {
        milestone
        status
    }
    departure_time
    departure_time_postfix
    arrival_time
    arrival_time_postfix
    transit_stations {
        number_of_flights
        stops
    }
    units_of_measure {
        weight
        volume
    }
}
query GetShipmentsByAwbs($shipmentNumbers: [String]!) {
    GetShipmentsByAwbs(shipmentNumbers: $shipmentNumbers) {
        ...ShipmentFragment
    }
}
"""

GET_SHIPMENT_ACTIVITY_QUERY = """
query GetShipmentActivityByAwb($shipmentNumber: String!) {
    GetShipmentActivityByAwb(shipmentNumber: $shipmentNumber) {
        items {
            event
            pieces
            reason
            airport_code
            event_time
            weight
            weight_unit
            from_carrier
            to_carrier
            uld_number
            arrival_time
            departure_time
            last_updated_time
            flight {
                flight_carrier_code
                flight_number
                flight_date
                origin
                destination
            }
        }
    }
}
"""


class CITrackingError(Exception):
    """Base exception for China Airlines Cargo tracking."""


class CIShipmentNotFoundError(CITrackingError):
    """Raised when shipment tracking details cannot be found for given AWB."""


class CICargoClient:
    """
    Production-ready China Airlines Cargo Tracking Client (Prefix 297 / CI).
    """

    def __init__(self, timeout_sec: int = 25, proxy: Optional[str] = None):
        self.timeout_sec = timeout_sec
        self.proxy = proxy
        self._cached_cookies: Dict[str, str] = {}
        self._token_expires_at: float = 0.0
        self._token_lock: Optional[asyncio.Lock] = None
        self._rate_lock: Optional[asyncio.Lock] = None
        self._last_request_ts: float = 0.0

    @staticmethod
    def normalize_awb(awb_input: str) -> Tuple[str, str, str, str]:
        """
        Normalize AWB string into (prefix, suffix, formatted_awb, full_digits).
        Examples:
          '297-77727974' -> ('297', '77727974', '297-77727974', '29777727974')
          '29777727974'  -> ('297', '77727974', '297-77727974', '29777727974')
          '77727974'     -> ('297', '77727974', '297-77727974', '29777727974')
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
                f"Invalid China Airlines prefix '{prefix}' in '{awb_input}'. Expected prefix {AIRLINE_PREFIX}."
            )
        if len(suffix) != 8:
            raise ValueError(
                f"Invalid China Airlines AWB '{awb_input}'. Expected 8-digit serial after prefix {AIRLINE_PREFIX}."
            )

        formatted = f"{prefix}-{suffix}"
        full_digits = f"{prefix}{suffix}"
        return prefix, suffix, formatted, full_digits

    def _get_token_lock(self) -> asyncio.Lock:
        if self._token_lock is None:
            self._token_lock = asyncio.Lock()
        return self._token_lock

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
    def _decode_jwt_exp(token: str) -> Optional[float]:
        try:
            parts = token.split(".")
            if len(parts) < 2:
                return None
            payload_b64 = parts[1]
            padding = "=" * (-len(payload_b64) % 4)
            decoded = base64.urlsafe_b64decode(payload_b64 + padding)
            payload = json.loads(decoded.decode("utf-8"))
            exp = payload.get("exp")
            return float(exp) if exp is not None else None
        except Exception:
            return None

    @staticmethod
    def _base_headers() -> Dict[str, str]:
        return {
            "User-Agent": random.choice(USER_AGENTS),
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": CI_ORIGIN,
            "Referer": CI_PORTAL_URL,
            "trigger-point": "portal-tracking",
        }

    async def _refresh_anonymous_session(self, client: httpx.AsyncClient) -> Dict[str, str]:
        """
        Load CI_PORTAL_URL to initialize ALB cookies, then execute loginAsAnonymousUser
        to obtain the ICO-NEO-PORTAL-Authorization anonymous JWT cookie.
        """
        portal_resp = await client.get(
            CI_PORTAL_URL,
            headers={"User-Agent": random.choice(USER_AGENTS)},
        )
        portal_resp.raise_for_status()

        await asyncio.sleep(random.uniform(0.4, 0.9))

        login_resp = await client.post(
            CI_GRAPHQL_URL,
            json={
                "operationName": "loginAsAnonymousUser",
                "variables": {},
                "query": LOGIN_ANONYMOUS_MUTATION,
            },
            headers=self._base_headers(),
        )
        login_resp.raise_for_status()
        body = login_resp.json()
        if body.get("errors"):
            raise CITrackingError(
                f"China Airlines anonymous login error: {body['errors']}"
            )

        cookies_dict = {c.name: c.value for c in client.cookies.jar}
        auth_cookie = cookies_dict.get(CI_AUTH_COOKIE_NAME)
        security = (body.get("data") or {}).get("loginAsAnonymousUser", {}).get("security") or {}
        id_token = security.get("id_token") or auth_cookie or ""

        if not auth_cookie and id_token:
            cookies_dict[CI_AUTH_COOKIE_NAME] = id_token
            client.cookies.set(CI_AUTH_COOKIE_NAME, id_token)

        if not cookies_dict.get(CI_AUTH_COOKIE_NAME):
            raise CITrackingError(
                f"China Airlines anonymous login did not yield {CI_AUTH_COOKIE_NAME} cookie."
            )

        exp_ts = self._decode_jwt_exp(cookies_dict[CI_AUTH_COOKIE_NAME])
        if exp_ts is None and security.get("exp"):
            try:
                exp_ts = float(security["exp"])
            except Exception:
                exp_ts = None
        if exp_ts is None:
            exp_ts = time.time() + 900.0

        self._cached_cookies = cookies_dict
        self._token_expires_at = exp_ts - 60.0
        return self._cached_cookies

    async def _ensure_session(
        self, client: httpx.AsyncClient, force_refresh: bool = False
    ) -> Dict[str, str]:
        async with self._get_token_lock():
            now = time.time()
            if (
                not force_refresh
                and self._cached_cookies.get(CI_AUTH_COOKIE_NAME)
                and now < self._token_expires_at
            ):
                for k, v in self._cached_cookies.items():
                    client.cookies.set(k, v)
                return self._cached_cookies
            if force_refresh:
                client.cookies.clear()
            return await self._refresh_anonymous_session(client)

    @staticmethod
    def _is_auth_error(resp: httpx.Response, body: Optional[Dict[str, Any]]) -> bool:
        if resp.status_code in (401, 403):
            return True
        if body and isinstance(body.get("errors"), list):
            err_txt = json.dumps(body["errors"]).lower()
            if any(
                kw in err_txt
                for kw in ("notloggedin", "not logged in", "unauthorized", "invalid_token", "expired", "forbidden")
            ):
                return True
        return False

    async def _post_graphql(
        self,
        client: httpx.AsyncClient,
        operation_name: str,
        query: str,
        variables: Dict[str, Any],
    ) -> Dict[str, Any]:
        await self._ensure_session(client, force_refresh=False)
        payload = {
            "operationName": operation_name,
            "variables": variables,
            "query": query,
        }

        max_attempts = 3
        for attempt in range(max_attempts):
            await self._polite_wait()
            resp = await client.post(
                CI_GRAPHQL_URL,
                json=payload,
                headers=self._base_headers(),
            )

            body: Optional[Dict[str, Any]] = None
            try:
                body = resp.json()
            except Exception:
                body = None

            if self._is_auth_error(resp, body):
                if attempt < max_attempts - 1:
                    logger.info("China Airlines session expired/unauthorized; refreshing anonymous cookie.")
                    await self._ensure_session(client, force_refresh=True)
                    continue
                raise CITrackingError(
                    f"China Airlines GraphQL authentication failed (HTTP {resp.status_code})."
                )

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt < max_attempts - 1:
                    await asyncio.sleep(random.uniform(1.5, 3.0) * (attempt + 1))
                    continue
                raise CITrackingError(
                    f"China Airlines GraphQL returned HTTP {resp.status_code}."
                )

            resp.raise_for_status()
            if body is None:
                raise CITrackingError("Invalid non-JSON response from China Airlines GraphQL.")

            if body.get("errors"):
                err_msg = json.dumps(body["errors"])
                if "not found" in err_msg.lower():
                    raise CIShipmentNotFoundError(err_msg)
                raise CITrackingError(f"China Airlines GraphQL error: {err_msg}")

            return body.get("data") or {}

        raise CITrackingError("China Airlines GraphQL request failed after retries.")

    @staticmethod
    def _parse_dt_key(ts: Optional[str]) -> float:
        if not ts:
            return 0.0
        cleaned = ts.strip()
        for fmt in ("%d %b %Y, %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(cleaned, fmt).timestamp()
            except ValueError:
                continue
        return 0.0

    def _parse_graphql_responses(
        self,
        summary_data: Dict[str, Any],
        activity_data: Optional[Dict[str, Any]],
        formatted_awb: str,
        full_digits: str,
    ) -> CITrackingResult:
        shipments = summary_data.get("GetShipmentsByAwbs") or []
        if not shipments:
            raise CIShipmentNotFoundError(
                f"China Airlines Cargo shipment {formatted_awb} not found."
            )

        s = shipments[0] or {}
        origin = (s.get("origin_airport_code") or "").strip().upper()
        destination = (s.get("destination_airport_code") or "").strip().upper()
        if not origin or not destination:
            raise CIShipmentNotFoundError(
                f"China Airlines Cargo shipment {formatted_awb} not found (missing origin/destination)."
            )

        pieces = s.get("pieces")
        if pieces is not None:
            try:
                pieces = int(pieces)
            except (TypeError, ValueError):
                pieces = None

        uom = s.get("units_of_measure") or {}
        w_unit = "kg" if (uom.get("weight") or "K").upper() == "K" else str(uom.get("weight"))
        v_unit = "m3" if (uom.get("volume") or "B").upper() == "B" else str(uom.get("volume"))

        stated_weight = s.get("stated_weight")
        gross_weight = f"{stated_weight} {w_unit}" if stated_weight is not None else None
        stated_vol = s.get("stated_volume")
        volume = f"{stated_vol} {v_unit}" if stated_vol is not None else None

        spc = (s.get("special_handling_code") or "").strip() or None
        goods_desc = (s.get("shipment_description") or "").strip() or None
        product_name = (s.get("product_name") or "").strip() or goods_desc or "General Air Cargo"
        dep_time = (s.get("departure_time") or "").strip() or None
        arr_time = (s.get("arrival_time") or "").strip() or None

        raw_items = ((activity_data or {}).get("GetShipmentActivityByAwb") or {}).get("items") or []

        # Deduplicate exact repeats and sort newest-first by (last_updated_time, event_time)
        seen_keys = set()
        deduped_items: List[Dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            event_code = (item.get("event") or "").strip().upper()
            airport = (item.get("airport_code") or "").strip().upper()
            ev_time = (item.get("event_time") or "").strip()
            upd_time = (item.get("last_updated_time") or "").strip()
            fl = item.get("flight") or {}
            fl_no = f"{(fl.get('flight_carrier_code') or '').strip()} {(fl.get('flight_number') or '').strip()}".strip()
            dedup_key = (event_code, airport, ev_time, upd_time, fl_no, item.get("uld_number") or "")
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            deduped_items.append(item)

        deduped_items.sort(
            key=lambda it: (
                self._parse_dt_key(it.get("last_updated_time")),
                self._parse_dt_key(it.get("event_time")),
            ),
            reverse=True,
        )

        milestones: List[CIMilestone] = []
        flights_map: Dict[str, CIFlightLeg] = {}

        for idx, item in enumerate(deduped_items):
            event_code = (item.get("event") or "STATUS").strip().upper()
            status_label = EVENT_STATUS_MAP.get(event_code, event_code)
            airport = (item.get("airport_code") or "").strip().upper() or None
            ev_time = (item.get("event_time") or "").strip() or None
            upd_time = (item.get("last_updated_time") or "").strip() or None
            uld_no = (item.get("uld_number") or "").strip() or None
            item_pcs = item.get("pieces")
            item_wt = item.get("weight")
            item_w_unit = (item.get("weight_unit") or "K").strip().upper()
            wt_str = f"{item_wt} {'kg' if item_w_unit == 'K' else item_w_unit}" if item_wt is not None else None

            fl = item.get("flight") or {}
            fl_carrier = (fl.get("flight_carrier_code") or "").strip()
            fl_num = (fl.get("flight_number") or "").strip()
            flight_no = f"{fl_carrier} {fl_num}".strip() if (fl_carrier or fl_num) else None
            fl_date = (fl.get("flight_date") or "").strip() or None
            fl_orig = (fl.get("origin") or "").strip().upper() or origin
            fl_dest = (fl.get("destination") or "").strip().upper() or destination

            if flight_no:
                if flight_no not in flights_map:
                    flights_map[flight_no] = CIFlightLeg(
                        flight_no=flight_no,
                        origin=fl_orig,
                        destination=fl_dest,
                        segment=f"{fl_orig}-{fl_dest}",
                        flight_date=fl_date,
                        uld_number=uld_no,
                        status=status_label,
                    )
                else:
                    existing = flights_map[flight_no]
                    if not existing.uld_number and uld_no:
                        existing.uld_number = uld_no
                    if not existing.flight_date and fl_date:
                        existing.flight_date = fl_date

            desc_parts = [f"{status_label} ({event_code})"]
            if airport:
                desc_parts.append(f"at {airport}")
            if flight_no:
                desc_parts.append(f"Flight {flight_no}")
            if uld_no:
                desc_parts.append(f"ULD {uld_no}")

            milestones.append(
                CIMilestone(
                    timestamp=ev_time or upd_time,
                    last_updated_time=upd_time,
                    event_code=event_code,
                    code=event_code,
                    status=status_label,
                    airport=airport,
                    station=airport,
                    description=" — ".join(desc_parts),
                    flight_no=flight_no,
                    uld_number=uld_no,
                    pieces=str(item_pcs) if item_pcs is not None else None,
                    weight=wt_str,
                    is_latest=(idx == 0),
                )
            )

        # Fallback to high-level summary milestones if activity items are empty
        if not milestones:
            for ms_obj in s.get("milestones") or []:
                if (ms_obj.get("status") or "").lower() == "done":
                    m_name = (ms_obj.get("milestone") or "STATUS").strip().title()
                    milestones.append(
                        CIMilestone(
                            status=m_name,
                            event_code=m_name[:3].upper(),
                            code=m_name[:3].upper(),
                            station=destination if "arr" in m_name.lower() or "del" in m_name.lower() else origin,
                            airport=destination if "arr" in m_name.lower() or "del" in m_name.lower() else origin,
                            is_latest=False,
                        )
                    )
            if milestones:
                milestones[-1].is_latest = True

        latest_ms = next((m for m in milestones if m.is_latest), milestones[0] if milestones else None)
        latest_status = latest_ms.status if latest_ms else "Confirmed"
        latest_station = (latest_ms.airport if latest_ms and latest_ms.airport else destination)
        latest_time = latest_ms.timestamp if latest_ms else (arr_time or dep_time)
        latest_activity = (
            f"{latest_ms.event_code or latest_ms.status} at {latest_station}"
            + (f" — {latest_time}" if latest_time else "")
            if latest_ms
            else latest_status
        )

        overview = CIOverview(
            awb=full_digits,
            formatted_awb=formatted_awb,
            origin=origin,
            destination=destination,
            route=f"{origin}-{destination}",
            pieces=pieces,
            gross_weight=gross_weight,
            volume=volume,
            goods_description=goods_desc,
            spc=spc,
            product_name=product_name,
            departure_time=dep_time,
            arrival_time=arr_time,
            status=latest_status,
            latest_activity=latest_activity,
            latest_station=latest_station,
            latest_time=latest_time,
            track_trace_url=TRACK_TRACE_AIRCARGO_URL,
            direct_portal_url=CI_PORTAL_URL,
        )

        return CITrackingResult(
            awb=full_digits,
            formatted_awb=formatted_awb,
            carrier=AIRLINE_NAME,
            carrier_code=AIRLINE_CODE,
            carrier_prefix=AIRLINE_PREFIX,
            overview=overview,
            flights=list(flights_map.values()),
            milestones=milestones,
        )

    async def track_async(self, awb_input: str) -> CITrackingResult:
        _, _, formatted_awb, full_digits = self.normalize_awb(awb_input)
        client_kwargs: Dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout_sec),
            "follow_redirects": True,
        }
        if self.proxy:
            client_kwargs["proxy"] = self.proxy

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                summary_data = await self._post_graphql(
                    client,
                    "GetShipmentsByAwbs",
                    GET_SHIPMENTS_BY_AWBS_QUERY,
                    {"shipmentNumbers": [full_digits]},
                )
                shipments = summary_data.get("GetShipmentsByAwbs") or []
                if not shipments:
                    raise CIShipmentNotFoundError(
                        f"China Airlines Cargo shipment {formatted_awb} not found."
                    )

                activity_data: Optional[Dict[str, Any]] = None
                try:
                    activity_data = await self._post_graphql(
                        client,
                        "GetShipmentActivityByAwb",
                        GET_SHIPMENT_ACTIVITY_QUERY,
                        {"shipmentNumber": full_digits},
                    )
                except CITrackingError as exc:
                    logger.warning(
                        "GetShipmentActivityByAwb failed for %s (%s); falling back to summary.",
                        formatted_awb,
                        exc,
                    )

                return self._parse_graphql_responses(
                    summary_data, activity_data, formatted_awb, full_digits
                )
        except CIShipmentNotFoundError:
            raise
        except httpx.HTTPError as exc:
            raise CITrackingError(
                f"China Airlines Cargo API error for {formatted_awb}: {exc}"
            ) from exc

    def track(self, awb_input: str, headless: bool = True) -> CITrackingResult:
        """
        Synchronous wrapper around track_async for compatibility with BulkCargoTracker and FastAPI.
        """
        try:
            asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, self.track_async(awb_input)).result()
        except RuntimeError:
            return asyncio.run(self.track_async(awb_input))
