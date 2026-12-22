"""
Enterprise Bulk Cargo Tracking Engine.
Coordinates concurrent, resilient, bot-detection-proof tracking across all 10 airline platforms.
Features domain-level concurrency limiting, random jitter, automatic retries, and unified normalization.
"""

import asyncio
import json
import time
import random
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from typing import Callable, Dict, List, Optional, Tuple, Any

import httpx
import requests
from pydantic import ValidationError

from airindia_tracker.client import AirIndiaCargoClient
from airindia_tracker.exceptions import AWBNotFoundException
from cargoflash_tracker.client import CargoFlashClient, CargoFlashShipmentNotFoundError
from emirates_tracker.client import EmiratesTrackerClient, EmiratesShipmentNotFoundError, EmiratesAuthenticationError
from indigo_tracker.client import IndigoCargoClient, IndigoShipmentNotFoundError
from kuwait_tracker.client import KuwaitCargoClient, KuwaitShipmentNotFoundError
from lufthansa_tracker.browser import LufthansaBrowserTracker
from lufthansa_tracker.client import LufthansaCargoClient
from lufthansa_tracker.exceptions import LufthansaShipmentNotFoundError
from neos_tracker.client import NeosCargoClient, NeosShipmentNotFoundError
from parcels_tracker.client import ParcelsTrackerClient, ParcelsShipmentNotFoundError
from qatar_tracker.client import QatarCargoClient, QatarShipmentNotFoundError
from virgin_tracker.client import VirginCargoClient, VirginShipmentNotFoundError
from turkish_tracker.client import TurkishCargoClient, TurkishShipmentNotFoundError, TurkishTrackingError
from etihad_tracker.client import EtihadCargoClient, EtihadShipmentNotFoundError, EtihadTrackingError
from saudia_tracker.client import SaudiaCargoClient, SaudiaShipmentNotFoundError, SaudiaTrackingError
from lot_tracker.client import LotCargoClient, LotShipmentNotFoundError, LotTrackingError
from korean_tracker.client import KoreanCargoClient, KoreanShipmentNotFoundError, KoreanTrackingError
from ethiopian_tracker.client import EthiopianCargoClient, EthiopianShipmentNotFoundError, EthiopianTrackingError
from dhl_tracker.client import DhlCargoClient, DhlShipmentNotFoundError, DhlTrackingError
from ana_tracker.client import AnaCargoClient, AnaShipmentNotFoundError, AnaTrackingError
from finnair_tracker.client import FinnairCargoClient, FinnairShipmentNotFoundError, FinnairTrackingError
from united_tracker.client import UnitedCargoClient, UnitedShipmentNotFoundError, UnitedTrackingError
from maskargo_tracker.client import MaskargoClient, MaskargoShipmentNotFoundError, MaskargoTrackingError
from afkl_tracker.client import AfklCargoClient, AfklShipmentNotFoundError, AfklTrackingError
from thai_tracker.client import ThaiCargoClient, ThaiShipmentNotFoundError, ThaiTrackingError
from j2_tracker.client import J2CargoClient, J2ShipmentNotFoundError, J2TrackingError
from fz_tracker.client import FZCargoClient, FZShipmentNotFoundError, FZTrackingError
from jl_tracker.client import JLCargoClient, JLShipmentNotFoundError, JLTrackingError
from ci_tracker.client import CICargoClient, CIShipmentNotFoundError, CITrackingError
from pathfinder_tracker.client import PathfinderClient, PFShipmentNotFoundError, PFTrackingError
from pathfinder_tracker.constants import PATHFINDER_DEFAULT_CARRIERS
from br_tracker.client import BRCargoClient, BRShipmentNotFoundError, BRTrackingError

from bulk_tracker.extractor import AWBExtractor, CARRIER_PREFIXES, KNOWN_GLOBAL_IATA_PREFIXES
from bulk_tracker.models import BulkTrackingSummary, UnifiedTrackingRecord
from bulk_tracker.normalizer import CarrierDataNormalizer
from bulk_tracker.circuit_breaker import circuit_breaker

logger = logging.getLogger("bulk_tracker")


class BulkCargoTracker:
    """
    Production-ready batch tracking engine.
    - Manages shared carrier clients to avoid redundant connection setup.
    - Limits domain-specific concurrency to prevent triggering airline WAFs and bot detection.
    - Injects polite jitter between consecutive requests to the same platform.
    - Recovers from transient connection resets with automatic backoff.
    """

    def __init__(self, max_global_workers: int = 2, max_domain_workers: int = 1, safe_mode: bool = True):
        from bulk_tracker.proxy_pool import install_requests_proxy_hook
        install_requests_proxy_hook()
        self.max_global_workers = max_global_workers
        self.max_domain_workers = max_domain_workers
        self.safe_mode = safe_mode

        self._pathfinder_client = PathfinderClient()
        # Singleton carrier clients (dedicated trackers take priority over Pathfinder)
        self.clients = {
            **{prefix: self._pathfinder_client for prefix in PATHFINDER_DEFAULT_CARRIERS},
            "312": IndigoCargoClient(),
            "703": NeosCargoClient(),
            "077": CargoFlashClient(),
            "157": QatarCargoClient(),
            "932": VirginCargoClient(),
            "125": ParcelsTrackerClient(),
            "229": KuwaitCargoClient(),
            "176": EmiratesTrackerClient(),
            "020": LufthansaCargoClient(),
            "098": AirIndiaCargoClient(),
            "235": TurkishCargoClient(),
            "607": EtihadCargoClient(),
            "065": SaudiaCargoClient(),
            "080": LotCargoClient(),
            "180": KoreanCargoClient(),
            "071": EthiopianCargoClient(),
            "615": DhlCargoClient(),
            "205": AnaCargoClient(),
            "105": FinnairCargoClient(),
            "016": UnitedCargoClient(),
            "232": MaskargoClient(),
            "074": AfklCargoClient(),
            "217": ThaiCargoClient(),
            "771": J2CargoClient(),
            "141": FZCargoClient(),
            "131": JLCargoClient(),
            "297": CICargoClient(),
            "695": BRCargoClient(),
        }

        # Domain level locks to prevent hammering any single airline portal
        self._carrier_locks: Dict[str, Lock] = {prefix: Lock() for prefix in CARRIER_PREFIXES}
        self._last_request_time: Dict[str, float] = {prefix: 0.0 for prefix in CARRIER_PREFIXES}
        self._global_lock = Lock()
        self._last_global_request_time: float = 0.0

    @staticmethod
    def identify_carrier(awb_input: str) -> Tuple[str, str, str, bool]:
        """
        Identifies carrier prefix, full name, 2-letter code, and active support status.
        Returns (prefix, carrier_name, carrier_code, is_supported).
        """
        digits = "".join(c for c in str(awb_input) if c.isdigit())
        if len(digits) >= 3:
            prefix = digits[:3]
            if prefix in CARRIER_PREFIXES:
                name, code = CARRIER_PREFIXES[prefix]
                return prefix, name, code, True
            if prefix in KNOWN_GLOBAL_IATA_PREFIXES:
                name, code = KNOWN_GLOBAL_IATA_PREFIXES[prefix]
                return prefix, name, code, False
            return prefix, f"IATA Carrier ({prefix})", "XX", False

        if len(digits) == 8:
            # 8 digits serial defaults to IndiGo (SmartKargo)
            return "312", CARRIER_PREFIXES["312"][0], CARRIER_PREFIXES["312"][1], True

        return "UNK", "Unknown Carrier", "XX", False

    def _polite_domain_delay(self, prefix: str):
        """
        Industry-standard human-like pacing (zero-detection mode):
        1. Global cross-carrier pacing (1.0 - 2.5s) prevents burst traffic signatures from your Mac IP.
        2. Per-domain delay (3.5 - 7.0s) ensures the same airline portal is never hit faster than a human user.
        """
        if self.safe_mode:
            with self._global_lock:
                now = time.time()
                g_elapsed = now - self._last_global_request_time
                g_target = random.uniform(1.0, 2.5)
                if self._last_global_request_time > 0 and g_elapsed < g_target:
                    time.sleep(g_target - g_elapsed)
                self._last_global_request_time = time.time()

        lock = self._carrier_locks.get(prefix)
        if not lock:
            return

        with lock:
            now = time.time()
            last_t = self._last_request_time.get(prefix, 0.0)
            if last_t > 0:
                elapsed = now - last_t
                target_delay = random.uniform(3.5, 7.0) if self.safe_mode else random.uniform(0.15, 0.35)
                if elapsed < target_delay:
                    time.sleep(target_delay - elapsed)
            self._last_request_time[prefix] = time.time()

    def _try_parcels_fallback(self, raw_awb: str, t0: float, prefix: str, carrier_name: str) -> Optional[UnifiedTrackingRecord]:
        """Attempt real tracking via ParcelsApp aggregator when a primary carrier portal is blocked or timing out."""
        if prefix == "125":
            return None
        try:
            logger.info(f"Self-healing fallback: querying ParcelsApp for {raw_awb} ({carrier_name})...")
            fb_res = self.clients["125"].track(raw_awb)
            rec = CarrierDataNormalizer.normalize_parcels(fb_res, raw_awb, time.time() - t0)
            if rec.status not in ("ERROR", "UNREACHABLE", "NOT_FOUND"):
                logger.info(f"Self-healing fallback succeeded for {raw_awb}: {rec.status}")
                return rec
        except Exception as fb_err:
            logger.debug(f"ParcelsApp self-heal fallback failed for {raw_awb}: {fb_err}")
        return None

    @staticmethod
    def _is_genuine_not_found(err: Optional[Exception] = None, res: Any = None) -> bool:
        """Return True if the API explicitly confirmed the AWB does not exist."""
        if res is not None:
            avail = getattr(res, "availabilityDetails", None)
            if isinstance(avail, dict) and avail.get("isAvailable") is False:
                return True
        if err is None:
            return False
        if isinstance(
            err,
            (
                PFShipmentNotFoundError,
                BRShipmentNotFoundError,
                LufthansaShipmentNotFoundError,
                AWBNotFoundException,
                TurkishShipmentNotFoundError,
            ),
        ):
            return True
        msg = str(err).lower()
        return any(tok in msg for tok in ("404", "no shipment found", "shipment not found", "not found"))

    @staticmethod
    def _is_recoverable_api_error(err: Exception) -> bool:
        """Return True for technical/recoverable API errors that warrant scraper fallback."""
        if isinstance(
            err,
            (
                TimeoutError,
                ConnectionError,
                httpx.TimeoutException,
                httpx.RequestError,
                requests.Timeout,
                requests.RequestException,
                json.JSONDecodeError,
                ValidationError,
                ValueError,
                KeyError,
                TypeError,
            ),
        ):
            return True
        msg = str(err).lower()
        return any(
            tok in msg
            for tok in (
                "timeout",
                "timed out",
                "401",
                "403",
                "429",
                "500",
                "502",
                "503",
                "504",
                "admin.user.notloggedin",
                "request rejected",
                "altcha",
                "captcha",
                "network",
                "connection",
                "json",
                "schema",
                "blocked",
            )
        )

    def _run_scraper_fallback(
        self,
        prefix: str,
        raw_awb: str,
        t0: float,
        carrier_name: str,
        carrier_code: str,
        api_error: str,
    ) -> Optional[UnifiedTrackingRecord]:
        """Execute existing scraper layer as fallback and tag source_mode='scraper_fallback'."""
        rec: Optional[UnifiedTrackingRecord] = None
        if prefix == "020":
            scraped = LufthansaBrowserTracker().scrape_tracking_data(raw_awb)
            rec = CarrierDataNormalizer.normalize_lufthansa(scraped, raw_awb, time.time() - t0)
        elif prefix == "235":
            scraped_tk = self.clients["235"].track(raw_awb, mode="scraper_only")
            rec = CarrierDataNormalizer.normalize_turkish(scraped_tk, raw_awb, time.time() - t0)
        else:
            rec = self._try_parcels_fallback(raw_awb, t0, prefix, carrier_name)

        if rec is not None:
            rec.source_mode = "scraper_fallback"
            rec.fallback_used = True
            rec.api_error = api_error[:240]
            circuit_breaker.record_success(prefix)
        return rec

    def _track_api_first_with_fallback(
        self,
        prefix: str,
        raw_awb: str,
        t0: float,
        carrier_name: str,
        carrier_code: str,
    ) -> UnifiedTrackingRecord:
        """
        Unified API-First with Automatic Scraper Fallback strategy for:
        Pathfinder (46 prefixes), EVA Air (695), Lufthansa (020), and Air India (098).
        """
        client = self.clients[prefix]
        try:
            if prefix == "020":
                try:
                    res = client.track(raw_awb, mode="api_only")
                except TypeError:
                    res = client.track(raw_awb)
                if self._is_genuine_not_found(res=res):
                    return CarrierDataNormalizer.create_error_record(
                        raw_awb,
                        f"Shipment {raw_awb} not found (availabilityDetails.isAvailable=False)",
                        time.time() - t0,
                        prefix=prefix,
                        carrier_name=carrier_name,
                        carrier_code=carrier_code,
                        status_override="NOT_FOUND",
                    )
                rec = CarrierDataNormalizer.normalize_lufthansa(res, raw_awb, time.time() - t0)
            elif prefix == "098":
                try:
                    res = client.track(raw_awb, mode="api_only")
                except TypeError:
                    res = client.track(raw_awb)
                rec = CarrierDataNormalizer.normalize_airindia(res, raw_awb, time.time() - t0)
            elif prefix == "235":
                try:
                    res = client.track(raw_awb, mode="api_only")
                except TypeError:
                    res = client.track(raw_awb)
                rec = CarrierDataNormalizer.normalize_turkish(res, raw_awb, time.time() - t0)
            elif prefix == "695":
                res = client.track(raw_awb)
                rec = CarrierDataNormalizer.normalize_br(res, raw_awb, time.time() - t0)
            else:
                res = client.track(raw_awb)
                rec = CarrierDataNormalizer.normalize_pathfinder(res, raw_awb, time.time() - t0)

            rec.source_mode = "api"
            rec.fallback_used = False
            rec.api_error = None
            circuit_breaker.record_success(prefix)
            return rec

        except Exception as api_err:
            if self._is_genuine_not_found(err=api_err):
                return CarrierDataNormalizer.create_error_record(
                    raw_awb,
                    str(api_err),
                    time.time() - t0,
                    prefix=prefix,
                    carrier_name=carrier_name,
                    carrier_code=carrier_code,
                    status_override="NOT_FOUND",
                )

            if not self._is_recoverable_api_error(api_err):
                raise

            api_error_type = type(api_err).__name__
            short_reason = f"{api_error_type}: {str(api_err)[:180]}"
            logger.warning(
                f"API failure for awb={raw_awb} prefix={prefix} api_error_type={api_error_type} "
                f"- falling back to scraper ({api_err})"
            )
            circuit_breaker.record_failure(prefix, str(api_err))

            try:
                fb_rec = self._run_scraper_fallback(
                    prefix=prefix,
                    raw_awb=raw_awb,
                    t0=t0,
                    carrier_name=carrier_name,
                    carrier_code=carrier_code,
                    api_error=short_reason,
                )
                if fb_rec is not None:
                    return fb_rec
                scraper_err_msg = "Scraper fallback returned no record"
            except Exception as scraper_err:
                scraper_err_msg = f"{type(scraper_err).__name__}: {scraper_err}"
                logger.error(f"Scraper fallback also failed for awb={raw_awb} prefix={prefix}: {scraper_err_msg}")

            err_rec = CarrierDataNormalizer.create_error_record(
                raw_awb,
                f"API failed ({short_reason}); Scraper fallback failed ({scraper_err_msg})",
                time.time() - t0,
                prefix=prefix,
                carrier_name=carrier_name,
                carrier_code=carrier_code,
            )
            err_rec.source_mode = "scraper_fallback"
            err_rec.fallback_used = True
            err_rec.api_error = short_reason
            return err_rec

    def track_single(self, raw_awb: str, max_retries: int = 2) -> UnifiedTrackingRecord:
        """
        Tracks a single AWB safely with automatic retry on transient network errors.
        Guarantees a clean UnifiedTrackingRecord is always returned without raising.
        Flags unsupported airline prefixes as SKIPPED.
        Flags unreachable / timed out portals as UNREACHABLE.
        """
        t0 = time.time()
        prefix, carrier_name, carrier_code, is_supported = self.identify_carrier(raw_awb)

        # 1. Immediate Skip for Unsupported IATA Airline Prefixes
        if not is_supported:
            logger.info(f"Skipping AWB {raw_awb}: IATA prefix '{prefix}' ({carrier_name}) is unsupported.")
            return CarrierDataNormalizer.create_error_record(
                raw_awb,
                f"IATA Prefix '{prefix}' ({carrier_name}) is not currently supported - Skipped",
                time.time() - t0,
                prefix=prefix,
                carrier_name=carrier_name,
                carrier_code=carrier_code,
                status_override="SKIPPED",
            )

        # 2. Adaptive Circuit Breaker Fallback Check
        if circuit_breaker.should_use_fallback(prefix):
            logger.info(f"Carrier {prefix} ({carrier_name}) circuit tripped; routing {raw_awb} to aggregator fallback...")
            try:
                res = self.clients["125"].track(raw_awb)
                return CarrierDataNormalizer.normalize_parcels(res, raw_awb, time.time() - t0)
            except Exception as fb_err:
                logger.warning(f"Aggregator fallback for {raw_awb} also failed: {fb_err}")

        # 3. Query Supported Carrier Portals
        for attempt in range(max_retries):
            try:
                self._polite_domain_delay(prefix)

                if prefix == "312":
                    res = self.clients["312"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_indigo(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "703":
                    res = self.clients["703"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_neos(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "077":
                    res = self.clients["077"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_cargoflash(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "157":
                    res = self.clients["157"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_qatar(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "932":
                    res = self.clients["932"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_virgin(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "125":
                    res = self.clients["125"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_parcels(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "229":
                    res = self.clients["229"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_kuwait(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "176":
                    try:
                        res = self.clients["176"].track(raw_awb)
                        rec = CarrierDataNormalizer.normalize_emirates(res, raw_awb, time.time() - t0)
                    except EmiratesAuthenticationError as auth_err:
                        if "not allowed by policy" in str(auth_err).lower():
                            raise
                        fb_rec = self._try_parcels_fallback(raw_awb, t0, prefix, carrier_name)
                        if fb_rec is not None:
                            circuit_breaker.record_success(prefix)
                            return fb_rec
                        raise
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix in ("020", "098", "235", "695") or isinstance(self.clients.get(prefix), PathfinderClient):
                    return self._track_api_first_with_fallback(
                        prefix=prefix,
                        raw_awb=raw_awb,
                        t0=t0,
                        carrier_name=carrier_name,
                        carrier_code=carrier_code,
                    )

                elif prefix == "607":
                    res = self.clients["607"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_etihad(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "065":
                    res = self.clients["065"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_saudia(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "080":
                    res = self.clients["080"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_lot(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "180":
                    res = self.clients["180"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_korean(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "071":
                    res = self.clients["071"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_ethiopian(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "615":
                    res = self.clients["615"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_dhl(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "205":
                    res = self.clients["205"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_ana(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "105":
                    res = self.clients["105"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_finnair(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "016":
                    res = self.clients["016"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_united(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "232":
                    res = self.clients["232"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_maskargo(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "074":
                    res = self.clients["074"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_afkl(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "217":
                    res = self.clients["217"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_thai(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "771":
                    res = self.clients["771"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_j2(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "141":
                    res = self.clients["141"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_fz(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "131":
                    res = self.clients["131"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_jl(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif prefix == "297":
                    res = self.clients["297"].track(raw_awb)
                    rec = CarrierDataNormalizer.normalize_ci(res, raw_awb, time.time() - t0)
                    circuit_breaker.record_success(prefix)
                    return rec

                elif isinstance(self.clients.get(prefix), PathfinderClient):
                    return self._track_api_first_with_fallback(
                        prefix=prefix,
                        raw_awb=raw_awb,
                        t0=t0,
                        carrier_name=carrier_name,
                        carrier_code=carrier_code,
                    )

                else:
                    return CarrierDataNormalizer.create_error_record(
                        raw_awb, f"Carrier prefix {prefix} not routed", time.time() - t0, prefix=prefix, carrier_name=carrier_name, carrier_code=carrier_code
                    )

            except (
                IndigoShipmentNotFoundError,
                NeosShipmentNotFoundError,
                CargoFlashShipmentNotFoundError,
                QatarShipmentNotFoundError,
                VirginShipmentNotFoundError,
                ParcelsShipmentNotFoundError,
                KuwaitShipmentNotFoundError,
                EmiratesShipmentNotFoundError,
                TurkishShipmentNotFoundError,
                EtihadShipmentNotFoundError,
                SaudiaShipmentNotFoundError,
                LotShipmentNotFoundError,
                KoreanShipmentNotFoundError,
                EthiopianShipmentNotFoundError,
                DhlShipmentNotFoundError,
                AnaShipmentNotFoundError,
                FinnairShipmentNotFoundError,
                UnitedShipmentNotFoundError,
                MaskargoShipmentNotFoundError,
                AfklShipmentNotFoundError,
                ThaiShipmentNotFoundError,
                J2ShipmentNotFoundError,
                FZShipmentNotFoundError,
                JLShipmentNotFoundError,
                CIShipmentNotFoundError,
                PFShipmentNotFoundError,
                BRShipmentNotFoundError,
            ) as e:
                # Cross-check ParcelsApp once before confirming NOT_FOUND (skip dummy 99999999)
                if "99999999" not in raw_awb:
                    fb_rec = self._try_parcels_fallback(raw_awb, t0, prefix, carrier_name)
                    if fb_rec is not None:
                        return fb_rec
                return CarrierDataNormalizer.create_error_record(
                    raw_awb, str(e), time.time() - t0, prefix=prefix, carrier_name=carrier_name, carrier_code=carrier_code
                )
            except Exception as e:
                err_str = str(e)
                logger.warning(f"Attempt {attempt + 1} tracking {raw_awb} ({carrier_name}) error: {err_str}")
                circuit_breaker.record_failure(prefix, err_str)
                if "not allowed by policy" in err_str.lower():
                    return CarrierDataNormalizer.create_error_record(
                        raw_awb, err_str, time.time() - t0, prefix=prefix, carrier_name=carrier_name, carrier_code=carrier_code
                    )
                if attempt < max_retries - 1:
                    time.sleep(1.0 * (attempt + 1))
                else:
                    fb_rec = self._try_parcels_fallback(raw_awb, t0, prefix, carrier_name)
                    if fb_rec is not None:
                        return fb_rec
                    return CarrierDataNormalizer.create_error_record(
                        raw_awb, err_str, time.time() - t0, prefix=prefix, carrier_name=carrier_name, carrier_code=carrier_code
                    )

        return CarrierDataNormalizer.create_error_record(
            raw_awb, "Tracking timed out after multiple retries", time.time() - t0, prefix=prefix, carrier_name=carrier_name, carrier_code=carrier_code
        )

    def track_batch(
        self,
        awb_inputs: List[str],
        progress_callback: Optional[Callable[[int, int, UnifiedTrackingRecord], None]] = None,
    ) -> BulkTrackingSummary:
        """
        Executes concurrent batch tracking across a list of AWBs.
        Calls optional progress_callback(completed, total, record) on each completed shipment.
        Returns a complete BulkTrackingSummary.
        """
        t_batch_start = time.time()
        cleaned_awbs = [AWBExtractor.clean_awb(a) for a in awb_inputs if str(a).strip()]
        total_count = len(cleaned_awbs)

        records_map: Dict[int, UnifiedTrackingRecord] = {}
        completed_count = 0

        # Run with ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=self.max_global_workers) as executor:
            future_to_idx = {
                executor.submit(self.track_single, awb): idx
                for idx, awb in enumerate(cleaned_awbs)
            }

            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                try:
                    record = future.result()
                except Exception as ex:
                    record = CarrierDataNormalizer.create_error_record(
                        cleaned_awbs[idx], f"Unexpected tracking failure: {ex}", 0.0
                    )

                records_map[idx] = record
                completed_count += 1

                if progress_callback:
                    try:
                        progress_callback(completed_count, total_count, record)
                    except Exception:
                        pass

        # Maintain original order of inputs
        ordered_records = [records_map[i] for i in range(total_count)]

        # Aggregate summary metrics
        total_time = round(time.time() - t_batch_start, 2)
        deliv = sum(1 for r in ordered_records if r.status == "DELIVERED")
        transit = sum(1 for r in ordered_records if r.status in ("IN_TRANSIT", "DEPARTED", "ARRIVED", "BOOKED", "ACCEPTED"))
        not_found = sum(1 for r in ordered_records if r.status == "NOT_FOUND")
        unreachable = sum(1 for r in ordered_records if r.status == "UNREACHABLE")
        skipped = sum(1 for r in ordered_records if r.status == "SKIPPED")
        errors = sum(1 for r in ordered_records if r.status == "ERROR")
        success = sum(1 for r in ordered_records if r.status in ("DELIVERED", "IN_TRANSIT", "DEPARTED", "ARRIVED", "BOOKED", "ACCEPTED"))

        return BulkTrackingSummary(
            total_requested=total_count,
            total_successful=success,
            total_delivered=deliv,
            total_in_transit=transit,
            total_not_found=not_found,
            total_unreachable=unreachable,
            total_skipped=skipped,
            total_errors=errors,
            total_time_sec=total_time,
            records=ordered_records,
        )

    async def track_batch_async(
        self,
        awb_inputs: List[str],
        max_concurrency: int = 4,
        progress_callback: Optional[Callable[[int, int, UnifiedTrackingRecord], None]] = None,
    ) -> BulkTrackingSummary:
        """
        Async batch tracking with asyncio.Semaphore concurrency guard (default 4).
        Isolates per-AWB failures so one failing shipment never aborts the rest of the batch.
        """
        t_batch_start = time.time()
        cleaned_awbs = [AWBExtractor.clean_awb(a) for a in awb_inputs if str(a).strip()]
        total_count = len(cleaned_awbs)
        sem = asyncio.Semaphore(max(1, max_concurrency))
        completed_count = 0
        lock = asyncio.Lock()

        async def _run_one(idx: int, awb: str) -> Tuple[int, UnifiedTrackingRecord]:
            nonlocal completed_count
            async with sem:
                try:
                    rec = await asyncio.to_thread(self.track_single, awb)
                except Exception as ex:
                    rec = CarrierDataNormalizer.create_error_record(
                        awb, f"Unexpected tracking failure: {ex}", 0.0
                    )
                if progress_callback:
                    async with lock:
                        completed_count += 1
                        try:
                            progress_callback(completed_count, total_count, rec)
                        except Exception:
                            pass
                return idx, rec

        results = await asyncio.gather(
            *(_run_one(i, awb) for i, awb in enumerate(cleaned_awbs)),
            return_exceptions=False,
        )
        ordered_records = [rec for _, rec in sorted(results, key=lambda x: x[0])]

        total_time = round(time.time() - t_batch_start, 2)
        deliv = sum(1 for r in ordered_records if r.status == "DELIVERED")
        transit = sum(1 for r in ordered_records if r.status in ("IN_TRANSIT", "DEPARTED", "ARRIVED", "BOOKED", "ACCEPTED"))
        not_found = sum(1 for r in ordered_records if r.status == "NOT_FOUND")
        unreachable = sum(1 for r in ordered_records if r.status == "UNREACHABLE")
        skipped = sum(1 for r in ordered_records if r.status == "SKIPPED")
        errors = sum(1 for r in ordered_records if r.status == "ERROR")
        success = sum(1 for r in ordered_records if r.status in ("DELIVERED", "IN_TRANSIT", "DEPARTED", "ARRIVED", "BOOKED", "ACCEPTED"))

        return BulkTrackingSummary(
            total_requested=total_count,
            total_successful=success,
            total_delivered=deliv,
            total_in_transit=transit,
            total_not_found=not_found,
            total_unreachable=unreachable,
            total_skipped=skipped,
            total_errors=errors,
            total_time_sec=total_time,
            records=ordered_records,
        )
