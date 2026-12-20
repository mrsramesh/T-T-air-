"""
Constants for Cargo Digital Factory / Pathfinder (46 Airline Prefixes).
"""

PF_BASE_URL = "https://pathfinder.digitalfactory.aero"
PF_CARRIERS_URL = "https://pathfinder.digitalfactory.aero/api/tracking/carriers"
PF_CHALLENGE_URL = "https://pathfinder.digitalfactory.aero/api/tracking/altcha-challenge"
PF_AWB_API_URL = "https://pathfinder.digitalfactory.aero/api/tracking/AWB"
TRACK_TRACE_AIRCARGO_URL = "https://www.track-trace.com/aircargo"

# Default fallback mapping of all 46 Pathfinder carriers (prefix -> (display_name, iata_code))
# Refreshed dynamically from PF_CARRIERS_URL (24h TTL) at runtime.
PATHFINDER_DEFAULT_CARRIERS = {
    "734": ("LATAM Cargo Chile / 4M (734)", "4M"),
    "130": ("Fly One Cargo (5F)", "5F"),
    "406": ("UPS Airlines Cargo (5X)", "5X"),
    "369": ("Atlas Air Cargo (5Y)", "5Y"),
    "919": ("Air Kiribati Cargo (6K)", "6K"),
    "572": ("Air Moldova Cargo (9U)", "9U"),
    "001": ("American Airlines Cargo (AA)", "AA"),
    "577": ("Azul Cargo (AD)", "AD"),
    "139": ("Aeromexico Cargo (AM)", "AM"),
    "147": ("Royal Air Maroc Cargo (AT)", "AT"),
    "396": ("French bee Cargo (BF)", "BF"),
    "672": ("Royal Brunei Cargo (BI)", "BI"),
    "999": ("Air China Cargo (CA)", "CA"),
    "503": ("Corendon Dutch Airlines (CD)", "CD"),
    "230": ("Copa Airlines Cargo (CM)", "CM"),
    "596": ("Nok Air Cargo (DD)", "DD"),
    "881": ("Condor Cargo (DE)", "DE"),
    "630": ("Sunclass Airlines (DK)", "DK"),
    "006": ("Delta Cargo (DL)", "DL"),
    "783": ("Iberojet Cargo (E9)", "E9"),
    "827": ("Emerald Airlines (EA)", "EA"),
    "072": ("Gulf Air Cargo (GF)", "GF"),
    "715": ("Thomas Cook / HQ Cargo (HQ)", "HQ"),
    "543": ("Aerocaribbean / JK Cargo (JK)", "JK"),
    "115": ("Air Serbia Cargo (JU)", "JU"),
    "142": ("Air Belgium Cargo (KF)", "KF"),
    "706": ("Kenya Airways Cargo (KQ)", "KQ"),
    "114": ("EL AL Cargo (LY)", "LY"),
    "076": ("Middle East Airlines Cargo (ME)", "ME"),
    "239": ("Air Mauritius Cargo (MK)", "MK"),
    "224": ("PLAY Cargo (OG)", "OG"),
    "988": ("Asiana Airlines Cargo (OZ)", "OZ"),
    "010": ("SkyUp Airlines Cargo (PQ)", "PQ"),
    "079": ("Philippine Airlines Cargo (PR)", "PR"),
    "157": ("Qatar Airways Cargo (QR)", "QR"),
    "923": ("Corsair Cargo (SS)", "SS"),
    "612": ("TUI fly Belgium / TB Cargo (TB)", "TB"),
    "217": ("Thai Airways Cargo (TG)", "TG"),
    "047": ("TAP Air Portugal Cargo (TP)", "TP"),
    "649": ("Air Transat Cargo (TS)", "TS"),
    "603": ("SriLankan Cargo (UL)", "UL"),
    "932": ("Virgin Atlantic Cargo (VS)", "VS"),
    "863": ("Thai Vietjet Air Cargo (VZ)", "VZ"),
    "395": ("Corendon Airlines Cargo (XC)", "XC"),
    "350": ("Air Premia Cargo (YP)", "YP"),
    "839": ("Eastar Jet Cargo (ZE)", "ZE"),
}
