"""
Lufthansa Cargo Production Client.
Fast, reliable direct REST API client for Lufthansa Cargo eTracking data.
"""

import re
import logging
from typing import Dict, Any, List, Optional
import requests

from .constants import API_ENDPOINT, AIRLINE_PREFIX, IATA_EVENT_MAP
from .models import (
    LufthansaAirport,
    LufthansaFlight,
    LufthansaStatusEvent,
    LufthansaBookingSegment,
    LufthansaOverview,
    LufthansaTrackingResult,
)

logger = logging.getLogger("lufthansa_tracker")


class LufthansaCargoClient:
    """Client for tracking Lufthansa Cargo shipments."""

    def __init__(self, timeout: int = 30):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.lufthansa-cargo.com",
            "Referer": "https://www.lufthansa-cargo.com/en/eservices/etracking",
        })

    @staticmethod
    def normalize_awb(awb_input: str) -> tuple[str, str]:
        """
        Normalize AWB input into (airline_prefix, 8_digit_serial).
        Accepts: '020-04585280', '020 04585280', '02004585280', or '04585280'.
        Returns: ('020', '04585280') and standard formatted '020-04585280'.
        """
        if not awb_input or not isinstance(awb_input, str):
            raise ValueError("AWB number cannot be empty.")

        cleaned = re.sub(r"[\s\-_]+", "", awb_input.strip())
        if not cleaned.isdigit():
            raise ValueError(f"Invalid AWB '{awb_input}': contains non-numeric characters.")

        if len(cleaned) == 8:
            prefix = AIRLINE_PREFIX
            serial = cleaned
        elif len(cleaned) == 11:
            prefix = cleaned[:3]
            serial = cleaned[3:]
        else:
            raise ValueError(
                f"Invalid AWB length for '{awb_input}'. Expected 8 or 11 digits."
            )

        return prefix, serial

    @staticmethod
    def format_awb(prefix: str, serial: str) -> str:
        """Format into standard display format e.g. '020-04585280'."""
        return f"{prefix}-{serial}"

    def _fetch_via_stealth_browser(self, api_url: str, full_awb: str, formatted: str) -> Dict[str, Any]:
        """Stealth Playwright fallback when Lufthansa Cargo WAF returns 403 to plain requests."""
        from bulk_tracker.browser_manager import BrowserManager

        with BrowserManager.launch_stealth_page(headless=True, timeout_ms=45000) as (page, ctx, _browser):
            try:
                nav_resp = page.goto("https://www.lufthansa-cargo.com/en/eservices/etracking", wait_until="load", timeout=40000)
                if nav_resp is not None and nav_resp.status == 403:
                    raise RuntimeError("Lufthansa Cargo landing page blocked in stealth browser (HTTP 403).")
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                page.wait_for_timeout(1500)
            except Exception as nav_err:
                nav_msg = str(nav_err)
                if any(tok in nav_msg for tok in ("ERR_NAME_NOT_RESOLVED", "ERR_CONNECTION_REFUSED", "ERR_PROXY_", "ERR_INTERNET_DISCONNECTED", "ERR_ACCESS_DENIED", "ERR_TUNNEL_", "HTTP 403")):
                    raise RuntimeError(f"Lufthansa Cargo portal unreachable in browser: {nav_msg}") from nav_err
                logger.debug(f"Lufthansa eTracking landing slow: {nav_err}")

            # Retry evaluate if page triggers a delayed JS redirect/challenge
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
                    # Fallback to Playwright APIRequestContext sharing browser cookies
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
                        raise RuntimeError(
                            f"Lufthansa stealth fetch failed ({eval_err}); context request also failed: {ctx_err}"
                        ) from eval_err

            if result is None and last_err:
                raise last_err

            status_code = int((result or {}).get("status") or 0)
            if status_code == 404:
                raise ValueError(f"No shipment found for AWB {formatted}.")
            if status_code != 200:
                raise RuntimeError(f"Lufthansa Cargo API blocked even in stealth browser (HTTP {status_code}).")
            import json as _json
            return _json.loads(result["text"])

    def track(self, awb_input: str) -> LufthansaTrackingResult:
        """Track a Lufthansa Cargo shipment by AWB number."""
        prefix, serial = self.normalize_awb(awb_input)
        full_awb = f"{prefix}{serial}"
        formatted = self.format_awb(prefix, serial)

        url = f"{API_ENDPOINT}/{full_awb}"

        data = None
        try:
            resp = self.session.get(url, timeout=self.timeout)
            if resp.status_code == 404:
                raise ValueError(f"No shipment found for AWB {formatted}.")
            if resp.status_code == 403:
                logger.warning(f"Lufthansa API returned 403 for {formatted}; attempting stealth Playwright fallback.")
                data = self._fetch_via_stealth_browser(url, full_awb, formatted)
            else:
                resp.raise_for_status()
                data = resp.json()
        except requests.RequestException as e:
            if "403" in str(e):
                data = self._fetch_via_stealth_browser(url, full_awb, formatted)
            else:
                raise RuntimeError(f"Network error communicating with Lufthansa Cargo API: {e}")

        if not isinstance(data, dict):
            raise RuntimeError(f"Invalid response from Lufthansa Cargo API for AWB {formatted}.")

        # Parse Overview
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

        # Last event message descriptor
        last_desc = awb_details.get("lastEventMessageDescriptor") or {}
        last_flight = last_desc.get("flight") or {}
        desig = last_flight.get("flightDesignator") or {}
        flight_str = f"{desig.get('carrierCode', '')}{desig.get('flightNumber', '')}"
        fl_date = last_flight.get("flightDate", "")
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

        # Parse Flight Information
        flights = []
        for fl in data.get("flightInformation") or []:
            fl_orig_data = fl.get("originAirport") or {}
            fl_dest_data = fl.get("destinationAirport") or {}
            flights.append(
                LufthansaFlight(
                    flight_number=fl.get("flightNumber") or "",
                    flight_date=fl.get("flightDate"),
                    origin=LufthansaAirport(code=fl_orig_data.get("airportCode", ""), name=fl_orig_data.get("airportName")),
                    destination=LufthansaAirport(code=fl_dest_data.get("airportCode", ""), name=fl_dest_data.get("airportName")),
                    scheduled_departure=fl.get("scheduledDepartureTime"),
                    actual_departure=fl.get("actualDepartureTime"),
                    scheduled_arrival=fl.get("scheduledArrivalTime"),
                    actual_arrival=fl.get("actualArrivalTime"),
                    aircraft_type=fl.get("aircraftType"),
                )
            )

        # Parse Status History (statusHistories)
        status_events = []
        for sh_item in data.get("statusHistories") or []:
            code = sh_item.get("cargoEventType") or ""
            station_info = sh_item.get("stationAirport") or {}
            station_code = station_info.get("airportCode", "")

            # Check actual vs planned
            actual = sh_item.get("actualCargoEvent") or {}
            planned = sh_item.get("planedCargoEvent") or {}

            is_actual = bool(actual.get("eventDateTime"))
            ev_time = actual.get("eventDateTime") or planned.get("eventDateTime")

            p_info = actual.get("pieceInformation") if is_actual else planned.get("pieceInformation")
            p_info = p_info or {}

            fl_obj = sh_item.get("flight") or {}
            fl_desig = fl_obj.get("flightDesignator") or {}
            fl_code = f"{fl_desig.get('carrierCode', '')}{fl_desig.get('flightNumber', '')}" if fl_desig else None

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

        # Parse Booking Segments
        booking_segments = []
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
            overview=overview,
            flights=flights,
            status_history=status_events,
            booking_segments=booking_segments,
        )
