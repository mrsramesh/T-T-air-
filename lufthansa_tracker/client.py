"""
Lufthansa Cargo Production Client.
API-first REST client with thread-safe manual delay / rate-limit protection,
exponential backoff retries, and Playwright DOM scraper fallback.
"""

import json
import logging
import os
import random
import re
import threading
import time
from typing import Any, Dict, List, Literal, Optional

import requests

from .browser import LufthansaBrowserTracker
from .constants import (
    AIRLINE_PREFIX,
    API_ENDPOINT,
    DEFAULT_BACKOFF_BASE_SEC,
    DEFAULT_MAX_RETRIES,
    DEFAULT_MIN_DELAY_SEC,
    IATA_EVENT_MAP,
)
from .exceptions import (
    LufthansaNetworkError,
    LufthansaRateLimitError,
    LufthansaShipmentNotFoundError,
    LufthansaTrackingError,
    LufthansaValidationError,
)
from .models import (
    LufthansaAirport,
    LufthansaBookingSegment,
    LufthansaFlight,
    LufthansaOverview,
    LufthansaStatusEvent,
    LufthansaTrackingResult,
)

logger = logging.getLogger("lufthansa_tracker")

TrackingMode = Literal["auto", "api_only", "scraper_only"]


class LufthansaCargoClient:
    """
    Production client for tracking Lufthansa Cargo (020) shipments.

    Features:
    - Direct REST API first (`api-external.lufthansa-cargo.com/stp/shipments-details/{awb}`)
    - Thread-safe manual delay (`min_delay_sec`) to avoid hitting API rate limits
    - Automatic retry with `Retry-After` / exponential backoff + jitter on 429 & 5xx
    - Automatic fallback to Stealth Browser API fetch (on 403) and Playwright DOM Scraper
    - Explicit `data_source` ('api' | 'api_stealth_browser' | 'scraper') on every result
    """

    def __init__(
        self,
        timeout: int = 30,
        min_delay_sec: Optional[float] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base_sec: float = DEFAULT_BACKOFF_BASE_SEC,
        mode: TrackingMode = "auto",
        enable_scraper_fallback: bool = True,
    ):
        if mode not in ("auto", "api_only", "scraper_only"):
            raise ValueError(f"Invalid mode '{mode}'. Expected 'auto', 'api_only', or 'scraper_only'.")

        if min_delay_sec is None:
            env_delay = os.getenv("LH_MIN_DELAY_SEC")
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

        self._rate_limit_lock = threading.Lock()
        self._last_request_ts: float = 0.0

        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.lufthansa-cargo.com",
            "Referer": "https://www.lufthansa-cargo.com/",
        })

    def _apply_manual_delay(self) -> None:
        """Enforce a thread-safe minimum delay between outbound API requests."""
        if self.min_delay_sec <= 0:
            return
        with self._rate_limit_lock:
            now = time.monotonic()
            elapsed = now - self._last_request_ts
            if self._last_request_ts > 0 and elapsed < self.min_delay_sec:
                sleep_for = self.min_delay_sec - elapsed
                logger.debug(f"Rate-limit guard: sleeping {sleep_for:.2f}s before next Lufthansa API call.")
                time.sleep(sleep_for)
            self._last_request_ts = time.monotonic()

    @staticmethod
    def normalize_awb(awb_input: str) -> tuple[str, str]:
        """
        Normalize AWB input into (airline_prefix, 8_digit_serial).
        Accepts: '020-04585280', '020 04585280', '02004585280', or '04585280'.
        Returns: ('020', '04585280').
        """
        if not awb_input or not isinstance(awb_input, str):
            raise LufthansaValidationError("AWB number cannot be empty.")

        cleaned = re.sub(r"[\s\-_]+", "", awb_input.strip())
        if not cleaned.isdigit():
            raise LufthansaValidationError(f"Invalid AWB '{awb_input}': contains non-numeric characters.")

        if len(cleaned) == 8:
            prefix = AIRLINE_PREFIX
            serial = cleaned
        elif len(cleaned) == 11:
            prefix = cleaned[:3]
            serial = cleaned[3:]
            if prefix != AIRLINE_PREFIX:
                raise LufthansaValidationError(
                    f"Invalid AWB prefix '{prefix}' for '{awb_input}'. Expected '{AIRLINE_PREFIX}' (Lufthansa Cargo)."
                )
        else:
            raise LufthansaValidationError(
                f"Invalid AWB length for '{awb_input}'. Expected 8 or 11 digits."
            )

        return prefix, serial

    @staticmethod
    def format_awb(prefix: str, serial: str) -> str:
        """Format into standard display format e.g. '020-04585280'."""
        return f"{prefix}-{serial}"

    def _fetch_via_api(self, url: str, formatted: str) -> Dict[str, Any]:
        """
        Call the direct Lufthansa Cargo REST API with manual delay,
        429 Retry-After handling, and exponential backoff on transient failures.
        """
        last_error: Optional[Exception] = None

        for attempt in range(self.max_retries):
            self._apply_manual_delay()
            try:
                resp = self.session.get(url, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = LufthansaNetworkError(
                    f"Network error communicating with Lufthansa Cargo API for {formatted}: {exc}"
                )
                if attempt < self.max_retries - 1:
                    wait = self.backoff_base_sec * (2 ** attempt) + random.uniform(0.1, 0.4)
                    logger.warning(
                        f"Lufthansa API network error for {formatted} (attempt {attempt + 1}/{self.max_retries}), "
                        f"retrying in {wait:.2f}s: {exc}"
                    )
                    time.sleep(wait)
                    continue
                raise last_error from exc

            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise LufthansaTrackingError(
                        f"Invalid JSON returned by Lufthansa Cargo API for AWB {formatted}: {exc}"
                    ) from exc
                if not isinstance(data, dict):
                    raise LufthansaTrackingError(
                        f"Unexpected API payload type ({type(data).__name__}) for AWB {formatted}."
                    )
                return data

            if resp.status_code == 404:
                raise LufthansaShipmentNotFoundError(f"No shipment found for AWB {formatted}.")

            if resp.status_code == 403:
                raise LufthansaTrackingError(f"Lufthansa Cargo API returned HTTP 403 (WAF/blocked) for {formatted}.")

            if resp.status_code == 429:
                retry_after_raw = resp.headers.get("Retry-After")
                try:
                    retry_after = float(retry_after_raw) if retry_after_raw else 0.0
                except ValueError:
                    retry_after = 0.0
                wait = max(retry_after, self.backoff_base_sec * (2 ** attempt)) + random.uniform(0.1, 0.5)
                last_error = LufthansaRateLimitError(
                    f"Lufthansa Cargo API rate limit hit (HTTP 429) for {formatted}."
                )
                if attempt < self.max_retries - 1:
                    logger.warning(
                        f"Lufthansa API 429 rate limit for {formatted} (attempt {attempt + 1}/{self.max_retries}), "
                        f"backing off {wait:.2f}s."
                    )
                    time.sleep(wait)
                    continue
                raise last_error

            if resp.status_code in (500, 502, 503, 504):
                last_error = LufthansaTrackingError(
                    f"Lufthansa Cargo API server error (HTTP {resp.status_code}) for {formatted}."
                )
                if attempt < self.max_retries - 1:
                    wait = self.backoff_base_sec * (2 ** attempt) + random.uniform(0.1, 0.4)
                    logger.warning(
                        f"Lufthansa API HTTP {resp.status_code} for {formatted} "
                        f"(attempt {attempt + 1}/{self.max_retries}), retrying in {wait:.2f}s."
                    )
                    time.sleep(wait)
                    continue
                raise last_error

            raise LufthansaTrackingError(
                f"Lufthansa Cargo API returned unexpected HTTP {resp.status_code} for {formatted}."
            )

        raise last_error or LufthansaTrackingError(f"Lufthansa Cargo API failed for {formatted}.")

    def _fetch_via_stealth_browser(self, api_url: str, full_awb: str, formatted: str) -> Dict[str, Any]:
        """Stealth Playwright fallback when Lufthansa Cargo WAF returns 403 to plain requests."""
        from bulk_tracker.browser_manager import BrowserManager

        with BrowserManager.launch_stealth_page(headless=True, timeout_ms=45000) as (page, ctx, _browser):
            try:
                nav_resp = page.goto(
                    "https://www.lufthansa-cargo.com/en/eservices/etracking",
                    wait_until="load",
                    timeout=40000,
                )
                if nav_resp is not None and nav_resp.status == 403:
                    raise LufthansaTrackingError("Lufthansa Cargo landing page blocked in stealth browser (HTTP 403).")
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                page.wait_for_timeout(1500)
            except LufthansaTrackingError:
                raise
            except Exception as nav_err:
                nav_msg = str(nav_err)
                if any(
                    tok in nav_msg
                    for tok in (
                        "ERR_NAME_NOT_RESOLVED",
                        "ERR_CONNECTION_REFUSED",
                        "ERR_PROXY_",
                        "ERR_INTERNET_DISCONNECTED",
                        "ERR_ACCESS_DENIED",
                        "ERR_TUNNEL_",
                        "HTTP 403",
                    )
                ):
                    raise LufthansaTrackingError(f"Lufthansa Cargo portal unreachable in browser: {nav_msg}") from nav_err
                logger.debug(f"Lufthansa eTracking landing slow: {nav_err}")

            result = None
            last_err = None
            for attempt in range(3):
                try:
                    result = page.evaluate(
                        """async (targetUrl) => {
                            const res = await fetch(targetUrl, {
                                method: 'GET',
                                headers: { 'Accept': 'application/json, text/plain, */*' },
                                credentials: 'include'
                            });
                            const text = await res.text();
                            return { status: res.status, text };
                        }""",
                        api_url,
                    )
                    break
                except Exception as eval_err:
                    last_err = eval_err
                    if "Execution context was destroyed" in str(eval_err) and attempt < 2:
                        try:
                            page.wait_for_load_state("load", timeout=10000)
                        except Exception:
                            pass
                        page.wait_for_timeout(1500)
                        continue
                    try:
                        api_resp = ctx.request.get(
                            api_url,
                            headers={
                                "Accept": "application/json, text/plain, */*",
                                "Origin": "https://www.lufthansa-cargo.com",
                                "Referer": "https://www.lufthansa-cargo.com/en/eservices/etracking",
                            },
                            timeout=15000,
                        )
                        result = {"status": api_resp.status, "text": api_resp.text()}
                        break
                    except Exception as ctx_err:
                        raise LufthansaTrackingError(
                            f"Lufthansa stealth fetch failed ({eval_err}); context request also failed: {ctx_err}"
                        ) from eval_err

            if result is None and last_err:
                raise LufthansaTrackingError(str(last_err)) from last_err

            status_code = int((result or {}).get("status") or 0)
            if status_code == 404:
                raise LufthansaShipmentNotFoundError(f"No shipment found for AWB {formatted}.")
            if status_code != 200:
                raise LufthansaTrackingError(
                    f"Lufthansa Cargo API blocked even in stealth browser (HTTP {status_code})."
                )
            return json.loads(result["text"])

    @staticmethod
    def _parse_api_response(
        data: Dict[str, Any],
        full_awb: str,
        formatted: str,
        data_source: str = "api",
        fallback_used: bool = False,
        api_error: Optional[str] = None,
    ) -> LufthansaTrackingResult:
        """Parse Lufthansa Cargo JSON payload into LufthansaTrackingResult."""
        awb_details = data.get("awbDetails") or {}
        orig = awb_details.get("originAirport") or {}
        dest = awb_details.get("destinationAirport") or {}
        pcs_info = awb_details.get("piecesInformation") or {}
        product_info = awb_details.get("product") or {}
        raw_latest = (awb_details.get("latestEvent") or "").strip().upper()
        if not raw_latest or raw_latest == "UNKNOWN":
            for sh_item in data.get("statusHistories") or []:
                ev_code = (sh_item.get("cargoEventType") or "").strip().upper()
                if ev_code:
                    raw_latest = ev_code
        latest_event = raw_latest or "UNKNOWN"

        last_desc = awb_details.get("lastEventMessageDescriptor") or {}
        last_flight = last_desc.get("flight") or {}
        desig = last_flight.get("flightDesignator") or {}
        flight_str = f"{desig.get('carrierCode', '')}{desig.get('flightNumber', '')}"
        fl_orig = (last_flight.get("originAirport") or {}).get("airportCode", "")
        fl_dest = (last_flight.get("destinationAirport") or {}).get("airportCode", "")

        event_desc = IATA_EVENT_MAP.get(latest_event, f"Latest status: {latest_event}")
        if flight_str and fl_orig and fl_dest:
            event_desc = f"{latest_event} - Shipment processed on flight {flight_str} ({fl_orig} - {fl_dest})"

        overview = LufthansaOverview(
            awb_number=full_awb,
            formatted_awb=formatted,
            origin=LufthansaAirport(code=orig.get("airportCode", ""), name=orig.get("airportName", "")),
            destination=LufthansaAirport(code=dest.get("airportCode", ""), name=dest.get("airportName", "")),
            latest_event=latest_event,
            latest_event_description=event_desc,
            pieces=int(pcs_info.get("piecesCount") or 0),
            gross_weight=float(pcs_info.get("piecesWeight") or 0.0),
            weight_unit="KG",
            volume=float(pcs_info.get("piecesVolume") or 0.0),
            volume_unit="CBM",
            product_name=product_info.get("productName"),
            product_code=product_info.get("productCode"),
            special_cargo_codes=product_info.get("specialCargoCodes") or [],
            latest_acceptance_time=awb_details.get("latestAcceptanceTime"),
            planned_availability_time=awb_details.get("plannedTimeOfAvailability"),
            actual_availability_time=awb_details.get("actualTimeOfAvailability"),
        )

        flights: List[LufthansaFlight] = []
        for fl in data.get("flightInformation") or []:
            fl_orig_data = fl.get("originAirport") or {}
            fl_dest_data = fl.get("destinationAirport") or {}
            flights.append(
                LufthansaFlight(
                    flight_number=fl.get("flightNumber") or "",
                    flight_date=fl.get("flightDate"),
                    origin=LufthansaAirport(
                        code=fl_orig_data.get("airportCode", ""),
                        name=fl_orig_data.get("airportName"),
                    ),
                    destination=LufthansaAirport(
                        code=fl_dest_data.get("airportCode", ""),
                        name=fl_dest_data.get("airportName"),
                    ),
                    scheduled_departure=fl.get("scheduledDepartureTime"),
                    actual_departure=fl.get("actualDepartureTime"),
                    scheduled_arrival=fl.get("scheduledArrivalTime"),
                    actual_arrival=fl.get("actualArrivalTime"),
                    aircraft_type=fl.get("aircraftType"),
                )
            )

        status_events: List[LufthansaStatusEvent] = []
        for sh_item in data.get("statusHistories") or []:
            code = sh_item.get("cargoEventType") or ""
            station_info = sh_item.get("stationAirport") or {}
            station_code = station_info.get("airportCode", "")

            actual = sh_item.get("actualCargoEvent") or {}
            planned = sh_item.get("planedCargoEvent") or {}

            is_actual = bool(actual.get("eventDateTime"))
            ev_time = actual.get("eventDateTime") or planned.get("eventDateTime")

            p_info = actual.get("pieceInformation") if is_actual else planned.get("pieceInformation")
            p_info = p_info or {}

            fl_obj = sh_item.get("flight") or {}
            fl_desig = fl_obj.get("flightDesignator") or {}
            fl_code = (
                f"{fl_desig.get('carrierCode', '')}{fl_desig.get('flightNumber', '')}"
                if fl_desig
                else None
            )

            status_events.append(
                LufthansaStatusEvent(
                    event_code=code,
                    event_name=IATA_EVENT_MAP.get(code, f"Status: {code}"),
                    station=station_code,
                    event_time=ev_time,
                    is_actual=is_actual,
                    pieces=p_info.get("piecesCount"),
                    weight=p_info.get("piecesWeight"),
                    flight_number=fl_code,
                    discrepancy_code=actual.get("discrepancyCode"),
                )
            )

        booking_segments: List[LufthansaBookingSegment] = []
        last_booking = (data.get("bookingDetailsInformation") or {}).get("lastBookingDetails") or {}
        for b_seg in last_booking.get("bookingSegments") or []:
            fl_obj = b_seg.get("flight") or {}
            desig = fl_obj.get("flightDesignator") or {}
            fl_str = f"{desig.get('carrierCode', '')}{desig.get('flightNumber', '')}"
            b_orig = (fl_obj.get("originAirport") or {}).get("airportCode", "")
            b_dest = (fl_obj.get("destinationAirport") or {}).get("airportCode", "")
            b_pcs = b_seg.get("piecesInformation") or {}

            booking_segments.append(
                LufthansaBookingSegment(
                    flight_number=fl_str,
                    origin=b_orig,
                    destination=b_dest,
                    flight_date=fl_obj.get("flightDate"),
                    booking_status=b_seg.get("bookingStatus"),
                    pieces=b_pcs.get("piecesCount"),
                    weight=b_pcs.get("piecesWeight"),
                    volume=b_pcs.get("piecesVolume"),
                )
            )

        return LufthansaTrackingResult(
            awb_number=full_awb,
            formatted_awb=formatted,
            data_source=data_source,
            fallback_used=fallback_used,
            api_error=api_error,
            overview=overview,
            flights=flights,
            status_history=status_events,
            booking_segments=booking_segments,
        )

    def track(
        self,
        awb_input: str,
        mode: Optional[TrackingMode] = None,
        enable_scraper_fallback: Optional[bool] = None,
    ) -> LufthansaTrackingResult:
        """
        Track a Lufthansa Cargo (020) shipment by AWB number.

        Modes:
        - 'auto' (default): Try direct REST API first; if it fails (403, 429, 5xx, network),
          fall back to stealth browser API fetch (on 403) and/or Playwright DOM scraper.
        - 'api_only': Only use direct REST API (never invoke browser/scraper).
        - 'scraper_only': Skip direct REST API and use Playwright DOM scraper directly.
        """
        active_mode = mode or self.mode
        if active_mode not in ("auto", "api_only", "scraper_only"):
            raise ValueError(f"Invalid mode '{active_mode}'. Expected 'auto', 'api_only', or 'scraper_only'.")

        use_fallback = self.enable_scraper_fallback if enable_scraper_fallback is None else enable_scraper_fallback

        prefix, serial = self.normalize_awb(awb_input)
        full_awb = f"{prefix}{serial}"
        formatted = self.format_awb(prefix, serial)
        url = f"{API_ENDPOINT}/{full_awb}"

        if active_mode == "scraper_only":
            logger.info(f"Tracking {formatted} in scraper_only mode.")
            result = LufthansaBrowserTracker().scrape_tracking_data(full_awb)
            result.fallback_used = False
            result.data_source = "scraper"
            return result

        # Primary: Direct REST API
        try:
            data = self._fetch_via_api(url, formatted)
            return self._parse_api_response(
                data,
                full_awb=full_awb,
                formatted=formatted,
                data_source="api",
                fallback_used=False,
            )
        except (LufthansaShipmentNotFoundError, LufthansaValidationError):
            raise
        except Exception as api_err:
            if active_mode == "api_only" or not use_fallback:
                raise

            api_err_msg = str(api_err)
            logger.warning(
                f"Primary Lufthansa API failed for {formatted} ({api_err_msg}); "
                "initiating fallback."
            )

            # If WAF 403 blocked plain requests, try stealth browser API fetch first
            if "403" in api_err_msg:
                try:
                    stealth_data = self._fetch_via_stealth_browser(url, full_awb, formatted)
                    return self._parse_api_response(
                        stealth_data,
                        full_awb=full_awb,
                        formatted=formatted,
                        data_source="api_stealth_browser",
                        fallback_used=True,
                        api_error=api_err_msg,
                    )
                except LufthansaShipmentNotFoundError:
                    raise
                except Exception as stealth_err:
                    logger.warning(
                        f"Stealth browser API fetch also failed for {formatted} ({stealth_err}); "
                        "falling back to Playwright DOM scraper."
                    )

            # Final fallback: Playwright DOM scraper
            try:
                scraped = LufthansaBrowserTracker().scrape_tracking_data(full_awb)
                scraped.data_source = "scraper"
                scraped.fallback_used = True
                scraped.api_error = api_err_msg
                return scraped
            except LufthansaShipmentNotFoundError:
                raise
            except Exception as scraper_err:
                raise LufthansaTrackingError(
                    f"Both Lufthansa API and DOM scraper fallback failed for {formatted}. "
                    f"API error: {api_err_msg} | Scraper error: {scraper_err}"
                ) from scraper_err
