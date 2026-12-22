"""
Air India Cargo Client (iCargo Neo Portal GraphQL Client).
Provides production-grade tracking with:
- Thread-safe anonymous session authentication & automatic renewal on 401/403/admin.user.notloggedIn
- Thread-safe manual delay & rate-limit protection (429 Retry-After + 5xx exponential backoff)
- Strict 098 AWB validation & null-safe GraphQL parsing
- Automatic scraper fallback (ParcelsApp) when primary GraphQL API fails
"""

import os
import random
import re
import threading
import time
import logging
from typing import List, Dict, Literal, Optional, Any
from concurrent.futures import ThreadPoolExecutor
import requests

from .constants import (
    PORTAL_BASE_URL,
    GRAPHQL_ENDPOINT,
    DEFAULT_AIRLINE_PREFIX,
    DEFAULT_MIN_DELAY_SEC,
    DEFAULT_MAX_RETRIES,
    DEFAULT_BACKOFF_BASE_SEC,
    IATA_EVENT_DESCRIPTIONS,
)
from .models import (
    Milestone,
    FlightSegment,
    ActivityEvent,
    ShipmentOverview,
    TrackingResult,
)
from .exceptions import (
    InvalidAWBFormatException,
    AWBNotFoundException,
    PortalAuthException,
    PortalAPIException,
)

logger = logging.getLogger("airindia_tracker")

TrackingMode = Literal["auto", "api_only", "scraper_only"]


class AirIndiaCargoClient:
    """Client for tracking Air India Cargo (098) shipments via iCargo Neo GraphQL + fallback."""

    def __init__(
        self,
        timeout: int = 35,
        min_delay_sec: Optional[float] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base_sec: float = DEFAULT_BACKOFF_BASE_SEC,
        mode: TrackingMode = "auto",
        enable_scraper_fallback: bool = True,
    ):
        if mode not in ("auto", "api_only", "scraper_only"):
            raise ValueError(f"Invalid mode '{mode}'. Expected 'auto', 'api_only', or 'scraper_only'.")

        if min_delay_sec is None:
            env_delay = os.getenv("AI_MIN_DELAY_SEC")
            try:
                min_delay_sec = float(env_delay) if env_delay is not None else DEFAULT_MIN_DELAY_SEC
            except ValueError:
                min_delay_sec = DEFAULT_MIN_DELAY_SEC

        self.timeout = timeout
        self.min_delay_sec = max(0.0, float(min_delay_sec))
        self.max_retries = max(1, int(max_retries))
        self.backoff_base_sec = max(0.1, float(backoff_base_sec))
        self.mode: TrackingMode = mode
        self.enable_scraper_fallback = enable_scraper_fallback

        self.session = requests.Session()
        self.id_token: Optional[str] = None
        self.token_expiry: float = 0.0
        self._auth_lock = threading.Lock()
        self._rate_limit_lock = threading.Lock()
        self._last_request_ts: float = 0.0

        self.base_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Origin": PORTAL_BASE_URL,
            "Referer": f"{PORTAL_BASE_URL}/icargoneoportal/app/main/",
        }

    def _apply_manual_delay(self) -> None:
        """Enforce a thread-safe minimum delay between outbound API requests."""
        if self.min_delay_sec <= 0:
            return
        with self._rate_limit_lock:
            now = time.monotonic()
            elapsed = now - self._last_request_ts
            if self._last_request_ts > 0 and elapsed < self.min_delay_sec:
                sleep_for = self.min_delay_sec - elapsed
                logger.debug(f"Air India rate-limit guard: sleeping {sleep_for:.2f}s.")
                time.sleep(sleep_for)
            self._last_request_ts = time.monotonic()

    @staticmethod
    def normalize_awb(awb_input: str) -> str:
        """
        Normalize AWB string into clean 11-digit format (e.g. '09830244056').
        Accepts: '098-30244056', '098 30244056', '09830244056', or '30244056'.
        """
        if not awb_input or not isinstance(awb_input, str):
            raise InvalidAWBFormatException("AWB number cannot be empty.")

        cleaned = re.sub(r"[\s\-_]+", "", awb_input.strip())
        if not cleaned.isdigit():
            raise InvalidAWBFormatException(
                f"Invalid AWB '{awb_input}': contains non-numeric characters."
            )

        if len(cleaned) == 8:
            cleaned = DEFAULT_AIRLINE_PREFIX + cleaned
        elif len(cleaned) == 11:
            if not cleaned.startswith(DEFAULT_AIRLINE_PREFIX):
                raise InvalidAWBFormatException(
                    f"Invalid AWB prefix '{cleaned[:3]}' for '{awb_input}'. "
                    f"Expected '{DEFAULT_AIRLINE_PREFIX}' (Air India Cargo)."
                )
        else:
            raise InvalidAWBFormatException(
                f"Invalid AWB length for '{awb_input}'. Expected 8 or 11 digits."
            )

        return cleaned

    @staticmethod
    def format_awb(awb_clean: str) -> str:
        """Format 11-digit AWB into standard '098-XXXXXXXX' display format."""
        if len(awb_clean) == 11:
            return f"{awb_clean[:3]}-{awb_clean[3:]}"
        return awb_clean

    def _ensure_authenticated(self, force_refresh: bool = False) -> None:
        """Ensure a valid anonymous session token exists (thread-safe)."""
        with self._auth_lock:
            now = time.time()
            if not force_refresh and self.id_token and now < (self.token_expiry - 60):
                return

            login_mutation = """
            mutation loginAsAnonymousUser {
                loginAsAnonymousUser {
                    security {
                        id_token
                        exp
                    }
                    loginProfile {
                        company_code
                        user_id
                    }
                    errors {
                        error_description
                        error_code
                    }
                }
            }
            """

            try:
                self._apply_manual_delay()
                resp = self.session.post(
                    GRAPHQL_ENDPOINT,
                    json={
                        "operationName": "loginAsAnonymousUser",
                        "query": login_mutation,
                        "variables": {},
                    },
                    headers=self.base_headers,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise PortalAuthException(f"Invalid JSON during anonymous login: {exc}") from exc

                payload = (data.get("data") or {}).get("loginAsAnonymousUser") or {}
                errors = payload.get("errors")
                if errors:
                    raise PortalAuthException(f"Anonymous login failed: {errors}")

                security = payload.get("security") or {}
                token = security.get("id_token")
                exp = security.get("exp", 3600)

                if not token:
                    raise PortalAuthException("No ID token returned by anonymous login.")

                self.id_token = token
                self.token_expiry = now + float(exp)
                logger.debug("Successfully acquired anonymous session token.")

            except requests.RequestException as exc:
                raise PortalAuthException(f"Network error during authentication: {exc}") from exc

    def _execute_query(
        self,
        operation_name: str,
        query: str,
        variables: Dict[str, Any],
        retry_on_unauth: bool = True,
    ) -> Dict[str, Any]:
        """Execute a GraphQL query with auth renewal (401/403/notloggedIn) and 429/5xx retries."""
        self._ensure_authenticated()

        payload = {
            "operationName": operation_name,
            "query": query,
            "variables": variables,
        }

        last_err: Optional[Exception] = None
        for attempt in range(self.max_retries):
            headers = dict(self.base_headers)
            headers["Authorization"] = f"Bearer {self.id_token}"
            headers["ICO-NEO-PORTAL-Authorization"] = self.id_token or ""

            self._apply_manual_delay()
            try:
                resp = self.session.post(
                    GRAPHQL_ENDPOINT,
                    json=payload,
                    headers=headers,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                last_err = PortalAPIException(f"Network error querying iCargo portal: {exc}")
                if attempt < self.max_retries - 1:
                    wait = self.backoff_base_sec * (2 ** attempt) + random.uniform(0.1, 0.4)
                    logger.warning(
                        f"Air India GraphQL network error ({operation_name}, attempt {attempt + 1}/{self.max_retries}), "
                        f"retrying in {wait:.2f}s: {exc}"
                    )
                    time.sleep(wait)
                    continue
                raise last_err from exc

            # Handle HTTP 401/403 by refreshing anonymous token once
            if resp.status_code in (401, 403):
                if retry_on_unauth:
                    logger.info(f"Air India HTTP {resp.status_code} on {operation_name}, renewing token and retrying...")
                    self._ensure_authenticated(force_refresh=True)
                    return self._execute_query(
                        operation_name, query, variables, retry_on_unauth=False
                    )
                raise PortalAuthException(
                    f"Air India portal returned HTTP {resp.status_code} even after token refresh."
                )

            # Handle HTTP 429 rate limit
            if resp.status_code == 429:
                retry_after_raw = resp.headers.get("Retry-After")
                try:
                    retry_after = float(retry_after_raw) if retry_after_raw else 0.0
                except ValueError:
                    retry_after = 0.0
                wait = max(retry_after, self.backoff_base_sec * (2 ** attempt)) + random.uniform(0.1, 0.5)
                last_err = PortalAPIException(f"Air India GraphQL rate limit hit (HTTP 429) on {operation_name}.")
                if attempt < self.max_retries - 1:
                    logger.warning(f"Air India HTTP 429 ({operation_name}), backing off {wait:.2f}s.")
                    time.sleep(wait)
                    continue
                raise last_err

            # Handle transient 5xx
            if resp.status_code in (500, 502, 503, 504):
                last_err = PortalAPIException(
                    f"Air India portal server error (HTTP {resp.status_code}) on {operation_name}."
                )
                if attempt < self.max_retries - 1:
                    wait = self.backoff_base_sec * (2 ** attempt) + random.uniform(0.1, 0.4)
                    logger.warning(f"Air India HTTP {resp.status_code} ({operation_name}), retrying in {wait:.2f}s.")
                    time.sleep(wait)
                    continue
                raise last_err

            if resp.status_code >= 400:
                raise PortalAPIException(
                    f"Air India portal returned HTTP {resp.status_code} on {operation_name}."
                )

            try:
                result = resp.json()
            except ValueError as exc:
                raise PortalAPIException(f"Invalid JSON returned by iCargo portal ({operation_name}): {exc}") from exc

            if not isinstance(result, dict):
                raise PortalAPIException(f"Unexpected GraphQL payload type ({type(result).__name__}).")

            errors = result.get("errors")
            if errors:
                first_err = errors[0].get("error_code") or errors[0].get("message")
                if "admin.user.notloggedIn" in str(first_err) and retry_on_unauth:
                    logger.info("Session expired (admin.user.notloggedIn), renewing token and retrying...")
                    self._ensure_authenticated(force_refresh=True)
                    return self._execute_query(
                        operation_name, query, variables, retry_on_unauth=False
                    )
                raise PortalAPIException(f"GraphQL error: {errors}")

            return result.get("data") or {}

        raise last_err or PortalAPIException(f"Air India GraphQL query {operation_name} failed.")

    def get_shipment_overview(self, awb_clean: str) -> ShipmentOverview:
        """Fetch general shipment metadata & milestones."""
        query = """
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

        data = self._execute_query(
            "GetShipmentsByAwbs", query, {"shipmentNumbers": [awb_clean]}
        )
        shipments = data.get("GetShipmentsByAwbs") or []
        if not shipments:
            raise AWBNotFoundException(
                f"No tracking data found for AWB {self.format_awb(awb_clean)}. "
                "Please verify the number."
            )

        item = shipments[0] or {}
        milestones = []
        overall_status = "UNKNOWN"

        for m in item.get("milestones") or []:
            m_name = m.get("milestone", "")
            m_stat = m.get("status", "")
            is_done = m_stat.lower() == "done"
            milestones.append(
                Milestone(milestone=m_name, status=m_stat, is_completed=is_done)
            )
            if is_done:
                overall_status = m_name

        if overall_status == "UNKNOWN" and milestones:
            overall_status = milestones[0].milestone

        units = item.get("units_of_measure") or {}
        w_unit = "KG" if units.get("weight") == "K" else units.get("weight", "KG")
        v_unit = "CBM" if units.get("volume") == "B" else units.get("volume", "CBM")

        transit = item.get("transit_stations") or {}
        n_flights = transit.get("number_of_flights", 0)

        return ShipmentOverview(
            awb_number=awb_clean,
            formatted_awb=self.format_awb(awb_clean),
            pieces=item.get("pieces") or 0,
            stated_weight=float(item.get("stated_weight") or 0.0),
            weight_unit=w_unit,
            stated_volume=float(item.get("stated_volume") or 0.0),
            volume_unit=v_unit,
            special_handling_code=item.get("special_handling_code"),
            product_name=item.get("product_name"),
            shipment_description=item.get("shipment_description"),
            origin_airport_code=item.get("origin_airport_code") or "",
            destination_airport_code=item.get("destination_airport_code") or "",
            overall_status=overall_status,
            milestones=milestones,
            number_of_flights=n_flights,
        )

    def get_tracking_view(self, awb_clean: str) -> List[FlightSegment]:
        """Fetch flight segments and routing details (Tracking View)."""
        booking_query = """
        query GetBookingDetails($shipmentKey: String!) {
            GetBookingDetails(shipmentKey: $shipmentKey) {
                arrival_date
                arrival_time
                arrival_time_type_postfix
                departure_date
                departure_time
                departure_time_type_postfix
                flight_carrier_code
                flight_number
                pieces
                segment_destination
                segment_origin
            }
        }
        """

        data = self._execute_query(
            "GetBookingDetails", booking_query, {"shipmentKey": awb_clean}
        )
        raw_segments = data.get("GetBookingDetails") or []

        segments = []
        for s in raw_segments:
            segments.append(
                FlightSegment(
                    carrier_code=s.get("flight_carrier_code"),
                    flight_number=s.get("flight_number"),
                    segment_origin=s.get("segment_origin"),
                    segment_destination=s.get("segment_destination"),
                    departure_date=s.get("departure_date"),
                    departure_time=s.get("departure_time"),
                    arrival_date=s.get("arrival_date"),
                    arrival_time=s.get("arrival_time"),
                    pieces=s.get("pieces"),
                )
            )

        return segments

    def get_activity_view(self, awb_clean: str) -> List[ActivityEvent]:
        """Fetch full chronological audit log of cargo activities (Activity View)."""
        activity_query = """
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
                    departure_time_postfix
                    arrival_time_postfix
                }
            }
        }
        """

        data = self._execute_query(
            "GetShipmentActivityByAwb", activity_query, {"shipmentNumber": awb_clean}
        )
        raw_items = (data.get("GetShipmentActivityByAwb") or {}).get("items") or []

        events = []
        for it in raw_items:
            code = it.get("event") or ""
            name = IATA_EVENT_DESCRIPTIONS.get(code, f"Status: {code}")
            flight_data = it.get("flight") or {}

            events.append(
                ActivityEvent(
                    event_code=code,
                    event_name=name,
                    airport_code=it.get("airport_code"),
                    event_time=it.get("event_time"),
                    pieces=it.get("pieces"),
                    weight=float(it.get("weight")) if it.get("weight") is not None else None,
                    weight_unit=it.get("weight_unit") or "K",
                    uld_number=it.get("uld_number"),
                    flight_carrier_code=flight_data.get("flight_carrier_code"),
                    flight_number=flight_data.get("flight_number"),
                    flight_date=flight_data.get("flight_date"),
                    flight_origin=flight_data.get("origin"),
                    flight_destination=flight_data.get("destination"),
                    last_updated_time=it.get("last_updated_time"),
                )
            )

        return events

    def _track_via_scraper_fallback(
        self, awb_clean: str, api_error: Optional[str] = None
    ) -> TrackingResult:
        """Fallback to ParcelsApp scraper when Air India GraphQL portal is unavailable."""
        from parcels_tracker.client import ParcelsTrackerClient, ParcelsShipmentNotFoundError

        formatted = self.format_awb(awb_clean)
        try:
            p_res = ParcelsTrackerClient().track(formatted)
        except ParcelsShipmentNotFoundError as exc:
            raise AWBNotFoundException(str(exc)) from exc

        ov = p_res.overview
        status_str = getattr(ov, "current_status", None) or getattr(ov, "status", None) or "IN_TRANSIT"
        overview = ShipmentOverview(
            awb_number=awb_clean,
            formatted_awb=formatted,
            pieces=int(getattr(ov, "pieces", 0) or 0),
            stated_weight=float(getattr(ov, "weight", 0.0) or 0.0),
            weight_unit="KG",
            stated_volume=0.0,
            volume_unit="CBM",
            origin_airport_code=getattr(ov, "origin", "") or "",
            destination_airport_code=getattr(ov, "destination", "") or "",
            overall_status=str(status_str),
            milestones=[],
            number_of_flights=0,
        )
        return TrackingResult(
            awb_number=awb_clean,
            formatted_awb=formatted,
            data_source="scraper_fallback",
            fallback_used=True,
            api_error=api_error,
            overview=overview,
            tracking_view=[],
            activity_view=[],
        )

    def track(
        self,
        awb_input: str,
        mode: Optional[TrackingMode] = None,
        enable_scraper_fallback: Optional[bool] = None,
    ) -> TrackingResult:
        """
        Comprehensive tracking function: normalizes AWB, queries overview,
        flight segments (Tracking View), and event audit trail (Activity View).
        Automatically falls back to scraper if primary GraphQL API fails (in 'auto' mode).
        """
        active_mode = mode or self.mode
        if active_mode not in ("auto", "api_only", "scraper_only"):
            raise ValueError(f"Invalid mode '{active_mode}'. Expected 'auto', 'api_only', or 'scraper_only'.")
        use_fallback = self.enable_scraper_fallback if enable_scraper_fallback is None else enable_scraper_fallback

        awb_clean = self.normalize_awb(awb_input)

        if active_mode == "scraper_only":
            return self._track_via_scraper_fallback(awb_clean, api_error=None)

        try:
            overview = self.get_shipment_overview(awb_clean)

            tracking_view: List[FlightSegment] = []
            try:
                tracking_view = self.get_tracking_view(awb_clean)
            except PortalAuthException:
                raise
            except Exception as tv_err:
                logger.warning(f"Air India GetBookingDetails partial failure for {awb_clean}: {tv_err}")

            activity_view: List[ActivityEvent] = []
            try:
                activity_view = self.get_activity_view(awb_clean)
            except PortalAuthException:
                raise
            except Exception as av_err:
                logger.warning(f"Air India GetShipmentActivityByAwb partial failure for {awb_clean}: {av_err}")

            return TrackingResult(
                awb_number=awb_clean,
                formatted_awb=self.format_awb(awb_clean),
                data_source="api",
                fallback_used=False,
                api_error=None,
                overview=overview,
                tracking_view=tracking_view,
                activity_view=activity_view,
            )
        except (AWBNotFoundException, InvalidAWBFormatException):
            raise
        except Exception as api_err:
            if active_mode == "api_only" or not use_fallback:
                raise
            api_err_msg = f"{type(api_err).__name__}: {str(api_err)[:180]}"
            logger.warning(
                f"Air India GraphQL API failed for {self.format_awb(awb_clean)} ({api_err_msg}); "
                "falling back to scraper."
            )
            try:
                return self._track_via_scraper_fallback(awb_clean, api_error=api_err_msg)
            except AWBNotFoundException:
                raise
            except Exception as fb_err:
                raise PortalAPIException(
                    f"Air India API and scraper fallback both failed for {self.format_awb(awb_clean)}. "
                    f"API error: {api_err_msg} | Scraper error: {fb_err}"
                ) from fb_err

    def track_batch(
        self, awb_list: List[str], max_workers: int = 5
    ) -> Dict[str, Any]:
        """Track multiple AWBs concurrently."""
        results: Dict[str, Any] = {}

        def _track_single(raw_awb: str):
            try:
                res = self.track(raw_awb)
                return raw_awb, res, None
            except Exception as e:
                return raw_awb, None, str(e)

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(_track_single, awb) for awb in awb_list]
            for future in futures:
                awb, res, err = future.result()
                if res:
                    results[awb] = res
                else:
                    results[awb] = {"error": err}

        return results
