"""
Lufthansa Cargo Browser Automation & DOM Scraper Fallback with Playwright.
Automates visual browser tracking: handles Cookie consent ('Deny'),
input normalization, search submission, DOM scraping fallback, and screenshot capture.
"""

import os
import re
import logging
from typing import Optional, Dict, Any, List
from playwright.sync_api import sync_playwright  # noqa: F401 (kept for backwards compatibility)

from .constants import PORTAL_URL, AIRLINE_PREFIX, IATA_EVENT_MAP
from .exceptions import (
    LufthansaShipmentNotFoundError,
    LufthansaTrackingError,
    LufthansaValidationError,
)
from .models import (
    LufthansaAirport,
    LufthansaFlight,
    LufthansaOverview,
    LufthansaStatusEvent,
    LufthansaTrackingResult,
)

logger = logging.getLogger("lufthansa_tracker.browser")

_KNOWN_EVENT_CODES = tuple(IATA_EVENT_MAP.keys())


class LufthansaBrowserTracker:
    """Automates tracking & DOM scraping via the live Lufthansa Cargo website using Playwright."""

    @staticmethod
    def extract_serial(awb_input: str) -> str:
        """Strip 020 prefix and non-digits to get the 8-digit serial number."""
        cleaned = re.sub(r"[\s\-_]+", "", (awb_input or "").strip())
        if not cleaned or not cleaned.isdigit():
            raise LufthansaValidationError(f"Invalid AWB '{awb_input}': expected 8 or 11 digits.")
        if len(cleaned) == 11:
            if not cleaned.startswith(AIRLINE_PREFIX):
                raise LufthansaValidationError(
                    f"Invalid AWB prefix '{cleaned[:3]}': expected '{AIRLINE_PREFIX}' for Lufthansa Cargo."
                )
            return cleaned[3:]
        if len(cleaned) == 8:
            return cleaned
        raise LufthansaValidationError(f"Invalid AWB length for '{awb_input}'. Expected 8 or 11 digits.")

    @staticmethod
    def _dismiss_cookie_banner(page: Any) -> None:
        deny_selectors = [
            "button:has-text('Deny')",
            "#consent-deny",
            "#onetrust-reject-all-handler",
            "button[data-testid='uc-deny-all-button']",
            ".uc-deny-all",
        ]
        for sel in deny_selectors:
            try:
                btn = page.locator(sel).first
                if btn.is_visible(timeout=2000):
                    btn.click()
                    logger.info("Successfully clicked Cookie 'Deny' button.")
                    break
            except Exception:
                pass

    def _navigate_and_search(self, page: Any, serial: str, timeout_ms: int) -> None:
        try:
            nav_resp = page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=timeout_ms)
            if nav_resp is not None and nav_resp.status == 403:
                raise LufthansaTrackingError("Lufthansa Cargo portal blocked in browser (HTTP 403).")
        except LufthansaTrackingError:
            raise
        except Exception as e:
            msg = str(e)
            if any(
                tok in msg
                for tok in (
                    "ERR_NAME_NOT_RESOLVED",
                    "ERR_CONNECTION_REFUSED",
                    "ERR_PROXY_",
                    "ERR_INTERNET_DISCONNECTED",
                    "ERR_ACCESS_DENIED",
                    "ERR_TUNNEL_",
                )
            ):
                raise LufthansaTrackingError(f"Lufthansa Cargo portal unreachable in browser: {msg}") from e
            logger.warning(f"Initial navigation slow/timed out: {e}")

        page.wait_for_timeout(2000)
        self._dismiss_cookie_banner(page)
        page.wait_for_timeout(800)

        input_selectors = [
            "input[placeholder*='Airwaybill number' i]",
            "input[name*='awb' i]",
            "input[type='text']",
        ]
        input_el = None
        for sel in input_selectors:
            try:
                el = page.locator(sel).first
                if el.is_visible(timeout=2000):
                    input_el = el
                    break
            except Exception:
                pass

        if input_el:
            input_el.fill(serial)
            logger.info(f"Entered serial '{serial}' into input field.")
            page.wait_for_timeout(400)

            search_selectors = [
                "button:has-text('Search')",
                "button[type='submit']",
            ]
            clicked = False
            for sel in search_selectors:
                try:
                    s_btn = page.locator(sel).first
                    if s_btn.is_visible(timeout=2000):
                        s_btn.click()
                        clicked = True
                        break
                except Exception:
                    pass

            if not clicked:
                input_el.press("Enter")

            page.wait_for_timeout(5000)
        else:
            direct_url = f"{PORTAL_URL}/tracking/-/awb/{AIRLINE_PREFIX}/{serial}"
            logger.info(f"Directly navigating to: {direct_url}")
            page.goto(direct_url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(5000)

    def track_in_browser(
        self,
        awb_input: str,
        headless: bool = True,
        screenshot_path: Optional[str] = None,
        timeout_ms: int = 30000,
    ) -> Dict[str, Any]:
        """
        Open the Lufthansa Cargo eTracking portal, handle cookie consent ('Deny'),
        fill in the AWB serial, click Search, and capture the result page.
        """
        serial = self.extract_serial(awb_input)
        logger.info(f"Initiating browser tracking for serial: {serial} (input: {awb_input})")

        from bulk_tracker.browser_manager import BrowserManager

        with BrowserManager.launch_stealth_page(headless=headless, timeout_ms=timeout_ms) as (page, context, browser):
            self._navigate_and_search(page, serial, timeout_ms)
            result_url = page.url
            if screenshot_path:
                os.makedirs(os.path.dirname(os.path.abspath(screenshot_path)), exist_ok=True)
                page.screenshot(path=screenshot_path, full_page=True)
                logger.info(f"Saved full page screenshot to {screenshot_path}")

            return {
                "awb_serial": serial,
                "result_url": result_url,
                "screenshot_path": screenshot_path,
                "status": "success",
            }

    @classmethod
    def parse_scraped_text(cls, body_text: str, full_awb: str, formatted_awb: str) -> LufthansaTrackingResult:
        """Parse rendered Lufthansa eTracking page text into a LufthansaTrackingResult."""
        if not body_text or len(body_text.strip()) < 30:
            raise LufthansaTrackingError(f"Scraped page returned empty content for AWB {formatted_awb}.")

        lower = body_text.lower()
        if any(
            phrase in lower
            for phrase in (
                "no shipment found",
                "shipment not found",
                "no data found for",
                "could not find any shipment",
                "awb not found",
            )
        ):
            raise LufthansaShipmentNotFoundError(f"No shipment found for AWB {formatted_awb} (via scraper).")

        # Origin / Destination IATA codes:
        # 1) Live shadow DOM layout: "Origin\nDestination\nDEL\nSDQ" or "DEL (Delhi)\nSDQ (Santo Domingo)"
        # 2) Single-line layout: "DEL -> SDQ"
        orig_code = ""
        dest_code = ""
        od_block = re.search(
            r"Origin\s+Destination\s+([A-Z]{3})\s+([A-Z]{3})\b",
            body_text,
            re.M,
        )
        if od_block:
            orig_code, dest_code = od_block.group(1), od_block.group(2)
        else:
            route_match = re.search(r"\b([A-Z]{3})\s*(?:→|➔|->|to)\s*([A-Z]{3})\b", body_text)
            if route_match:
                orig_code, dest_code = route_match.group(1), route_match.group(2)
            else:
                orig_m = re.search(r"(?:Origin|From)\s*[:\-]?\s*([A-Z]{3})\b", body_text, re.I)
                dest_m = re.search(r"(?:Destination|To)\s*[:\-]?\s*([A-Z]{3})\b", body_text, re.I)
                if orig_m:
                    orig_code = orig_m.group(1).upper()
                if dest_m:
                    dest_code = dest_m.group(1).upper()

        # Pieces, weight, volume (supports both "Pieces\n15" and "15 pcs")
        pcs_m = re.search(r"Pieces\s*[:\-]?\s*(\d+)\b", body_text, re.I) or re.search(
            r"(\d+)\s*(?:pcs|pieces|piece)\b", body_text, re.I
        )
        wt_m = re.search(r"Weight\s*[:\-]?\s*(\d+(?:[.,]\d+)?)\s*(?:kg|kgs)?\b", body_text, re.I) or re.search(
            r"(\d+(?:[.,]\d+)?)\s*(?:kg|kgs)\b", body_text, re.I
        )
        vol_m = re.search(r"Volume\s*[:\-]?\s*(\d+(?:[.,]\d+)?)\s*(?:m³|m3|cbm)?\b", body_text, re.I) or re.search(
            r"(\d+(?:[.,]\d+)?)\s*(?:m³|m3|cbm)\b", body_text, re.I
        )

        pieces = int(pcs_m.group(1)) if pcs_m else 0
        weight = float(wt_m.group(1).replace(",", "")) if wt_m else 0.0
        volume = float(vol_m.group(1).replace(",", "")) if vol_m else 0.0

        # Product name & code
        prod_m = re.search(r"Product\s*\n\s*([^\n]+)", body_text)
        product_name = prod_m.group(1).strip() if prod_m else None
        pcode_m = re.search(r"Product code\s*\n\s*([A-Z0-9]+)", body_text)
        product_code = pcode_m.group(1).strip() if pcode_m else None

        # Latest event code & description ("Latest event:\nNFD - Your shipment is ready...")
        event_pattern = r"\b(" + "|".join(_KNOWN_EVENT_CODES) + r")\b"
        latest_block = re.search(r"Latest event\s*:?\s*\n?\s*([A-Z]{3})\s*-\s*([^\n]+)", body_text, re.I)
        found_codes = re.findall(event_pattern, body_text)
        if latest_block and latest_block.group(1).upper() in _KNOWN_EVENT_CODES:
            latest_event = latest_block.group(1).upper()
            event_desc = f"{latest_event} - {latest_block.group(2).strip()}"
        else:
            latest_event = found_codes[0] if found_codes else "UNKNOWN"
            event_desc = IATA_EVENT_MAP.get(latest_event, f"Scraped status: {latest_event}")

        # Flight numbers (e.g., LH761, 4Y002, LH6982S)
        flight_nums = list(dict.fromkeys(re.findall(r"\b((?:LH|4Y|EW|CL|EN)\s*\d{2,5}[A-Z]?)\b", body_text)))
        flights: List[LufthansaFlight] = [
            LufthansaFlight(
                flight_number=fn.replace(" ", ""),
                origin=LufthansaAirport(code=orig_code),
                destination=LufthansaAirport(code=dest_code),
            )
            for fn in flight_nums
        ]

        # Build status history from detected event codes
        status_history: List[LufthansaStatusEvent] = []
        seen_codes = set()
        for code in found_codes:
            if code in seen_codes:
                continue
            seen_codes.add(code)
            status_history.append(
                LufthansaStatusEvent(
                    event_code=code,
                    event_name=IATA_EVENT_MAP.get(code, f"Status: {code}"),
                    is_actual=True,
                )
            )

        if not orig_code and not dest_code and latest_event == "UNKNOWN" and pieces == 0 and weight == 0.0:
            raise LufthansaTrackingError(
                f"DOM scraper could not extract shipment fields for AWB {formatted_awb}."
            )

        overview = LufthansaOverview(
            awb_number=full_awb,
            formatted_awb=formatted_awb,
            origin=LufthansaAirport(code=orig_code),
            destination=LufthansaAirport(code=dest_code),
            latest_event=latest_event,
            latest_event_description=event_desc,
            pieces=pieces,
            gross_weight=weight,
            weight_unit="KG",
            volume=volume,
            volume_unit="CBM",
            product_name=product_name,
            product_code=product_code,
        )

        return LufthansaTrackingResult(
            awb_number=full_awb,
            formatted_awb=formatted_awb,
            data_source="scraper",
            fallback_used=True,
            overview=overview,
            flights=flights,
            status_history=status_history,
            booking_segments=[],
        )

    def scrape_tracking_data(
        self,
        awb_input: str,
        headless: bool = True,
        timeout_ms: int = 35000,
        screenshot_path: Optional[str] = None,
    ) -> LufthansaTrackingResult:
        """
        Full Playwright DOM scraping fallback: opens the Lufthansa eTracking portal,
        submits the AWB, waits for rendered content, and parses the DOM into LufthansaTrackingResult.
        """
        serial = self.extract_serial(awb_input)
        full_awb = f"{AIRLINE_PREFIX}{serial}"
        formatted_awb = f"{AIRLINE_PREFIX}-{serial}"
        logger.info(f"Running Playwright DOM scraper fallback for {formatted_awb}")

        from bulk_tracker.browser_manager import BrowserManager

        with BrowserManager.launch_stealth_page(headless=headless, timeout_ms=timeout_ms) as (page, _ctx, _browser):
            self._navigate_and_search(page, serial, timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass

            if screenshot_path:
                os.makedirs(os.path.dirname(os.path.abspath(screenshot_path)), exist_ok=True)
                page.screenshot(path=screenshot_path, full_page=True)

            body_text = page.evaluate(
                """() => {
                    const nl = String.fromCharCode(10);
                    function getText(node) {
                        if (!node) return '';
                        if (node.tagName === 'STYLE' || node.tagName === 'SCRIPT' || node.tagName === 'NOSCRIPT') {
                            return '';
                        }
                        let out = '';
                        if (node.nodeType === 3) {
                            const t = node.textContent.trim();
                            if (t) out += t + nl;
                        }
                        if (node.shadowRoot) {
                            out += getText(node.shadowRoot);
                        }
                        for (const child of (node.childNodes || [])) {
                            out += getText(child);
                        }
                        return out;
                    }
                    return getText(document.body);
                }"""
            )
            return self.parse_scraped_text(body_text, full_awb=full_awb, formatted_awb=formatted_awb)
