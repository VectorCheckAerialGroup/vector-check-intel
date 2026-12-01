"""
VECTOR CHECK AERIAL GROUP INC. — Meteomatics API Provider

Translates Meteomatics' weather API into the same response shape that the
rest of ARMS expects from Open-Meteo. The goal is provider transparency:
downstream code (the dashboard, the sounding, the impact matrix, etc.) sees
a uniform `{"hourly": {...}, "elevation": ..., "_run_info": {...}}` dict
regardless of which provider actually served the data.

PROVIDER NOTES:
  Meteomatics auth:        HTTP Basic (user + password from secrets.toml)
  URL structure:           https://api.meteomatics.com/{validdate}/{params}/{lat,lon}/json?model=X
  Parameter naming:        explicit units, e.g. t_2m:C, wind_speed_10m:kn
  Response shape:          per-parameter array of (lat, lon) → list of {date, value}
                           — flattened here into Open-Meteo's parallel-arrays format
  Time range syntax:       2026-05-29T00:00:00Z--2026-06-01T00:00:00Z:PT1H

UNIT DISCIPLINE:
  All wind queried in `:kn` (knots), all temps in `:C` (Celsius), all
  pressures in `:hPa`. No conversion needed downstream.

CREDENTIALS:
  Required in secrets.toml:
    [meteomatics]
    user = "your_username"
    password = "your_password"
"""

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Optional

import streamlit as st

from modules.http_client import fetch_json, HttpFetchError

logger = logging.getLogger("arms.meteomatics")

METEOMATICS_BASE = "https://api.meteomatics.com"
DEFAULT_TIMEOUT_S = 20.0     # Meteomatics batched queries (esp. MIX) are large
                             # and legitimately slow; 12 s caused false timeouts
                             # that tripped the breaker on a healthy service.
                             # A genuinely dead server costs ~42 s once, then the
                             # circuit fails everything fast for the cooldown.

# =============================================================================
# CIRCUIT BREAKER
# =============================================================================
# When Meteomatics is unreachable, every section that touches it (primary
# forecast, ensemble, scorecard, soundings) would otherwise independently pay
# a full timeout x retry chain — turning one provider outage into a multi-
# minute page load. The breaker converts that into: pay the timeout ONCE,
# then fail-fast (0 s) everywhere for a cooldown, then a single probe re-tests.
# Module-level state deliberately spans sessions and threads.
import time as _time

_MM_CIRCUIT = {"open_until": 0.0}
MM_CIRCUIT_COOLDOWN_S = 180.0   # fail-fast window after a failure

# CONCURRENCY GATE — Meteomatics enforces a parallel-request limit on trial
# accounts. A cold-start (every deploy!) fires the primary forecast, the
# ensemble, and the scorecard's threaded fetches simultaneously, breaching
# that limit -> 429s -> "Meteomatics unavailable" right after each update.
# This semaphore caps ARMS-wide MM concurrency; excess requests queue for a
# moment instead of being rejected. Deploy-correlated outages end here.
import threading as _threading
_MM_GATE = _threading.Semaphore(3)


class MeteomaticsCircuitOpen(Exception):
    """Raised (fail-fast) when Meteomatics recently failed and the cooldown
    has not elapsed. Callers treat this exactly like a fetch failure."""


def mm_circuit_open() -> bool:
    return _time.time() < _MM_CIRCUIT["open_until"]


def mm_record_failure() -> None:
    _MM_CIRCUIT["open_until"] = _time.time() + MM_CIRCUIT_COOLDOWN_S


def mm_record_success() -> None:
    _MM_CIRCUIT["open_until"] = 0.0


def _mm_fetch_json(url: str, timeout: float = DEFAULT_TIMEOUT_S,
                   retries: int = 1, basic_auth=None, can_trip: bool = True):
    """All Meteomatics JSON fetches route through here so the circuit breaker
    sees every call. Raises MeteomaticsCircuitOpen instantly while the
    circuit is open.

    CRITICAL CLASSIFICATION RULE: the circuit only trips on failures that
    indicate the SERVICE is unreachable — network/timeout errors (status None)
    and 5xx. A 4xx (404/401/...) is the service being alive and answering;
    Meteomatics 404s are a routine, designed event in ARMS (all-or-nothing
    parameter semantics), and treating them as outages previously caused the
    breaker to fabricate provider-down states on a healthy service.

    can_trip=False exempts low-value probe calls (e.g. elevation lookup) from
    opening the circuit, so a single slow micro-request cannot take down the
    provider for the whole app.
    """
    from modules.http_client import fetch_json as _fj, HttpFetchError
    if mm_circuit_open():
        raise MeteomaticsCircuitOpen(
            "Meteomatics circuit open (recent failure) — failing fast")
    try:
        with _MM_GATE:
            result = _fj(url, timeout=timeout, retries=retries,
                         basic_auth=basic_auth)
        mm_record_success()
        return result
    except HttpFetchError as e:
        status = getattr(e, "status", None)
        if status is not None and 400 <= status < 500:
            # Service answered — it's ALIVE. Do not trip; a 4xx even closes
            # the circuit (proof of reachability). Re-raise for the caller's
            # own 404/param handling.
            mm_record_success()
        elif can_trip:
            mm_record_failure()
        raise
    except Exception:
        # Non-HTTP exception (raw socket/timeout leak) — network-class.
        if can_trip:
            mm_record_failure()
        raise


# =============================================================================
# MODEL CATALOG
# =============================================================================
# Each entry: Meteomatics `model=` value
# Vendor IDs from Meteomatics "Models and Data Sources" (2026-12-01). The
# previous list held "dwd-icon" and "ukmo-euro4", which the API rejects
# ("couldn't parse ... as a source", self-test 2026-12-01). Which of these
# the VCAG licence grants is decided by model_catalog's live probe.
# Published lead times shorter than ARMS' 72 h request (vendor docs).
MM_MAX_LEAD_HOURS = {
    "mm-us1k": 48, "ncep-hrrr": 48, "dwd-icon-d2": 45, "mf-arome": 51,
}

METEOMATICS_MODELS = {m: m for m in (
    "mix", "mm-us1k", "mm-euro1k",
    "ecmwf-ifs", "ecmwf-aifs", "ecmwf-ens",
    "ncep-gfs", "ncep-hrrr", "cmc-gem",
    "dwd-icon-global", "dwd-icon-eu", "dwd-icon-d2",
    "mf-arome", "ukmo-um10",
    "ai-graphcast-ecmwf-ifs", "ai-fourcast-ecmwf-ifs",
)}


# =============================================================================
# PARAMETER MAPPING
# =============================================================================
# Open-Meteo name → Meteomatics parameter expression

# Surface variables — these mirror the fetch_mission_data hourly_vars set in
# data_ingest.py so downstream code can treat the response identically.
_SURFACE_PARAMS = {
    "temperature_2m":             "t_2m:C",
    "relative_humidity_2m":       "relative_humidity_2m:p",
    "wind_speed_10m":             "wind_speed_10m:kn",
    "wind_direction_10m":         "wind_dir_10m:d",
    "wind_gusts_10m":             "wind_gusts_10m_1h:kn",
    "wind_speed_80m":             "wind_speed_80m:kn",
    "wind_speed_120m":            "wind_speed_120m:kn",
    "wind_speed_180m":            "wind_speed_180m:kn",
    "wind_direction_80m":         "wind_dir_80m:d",
    "wind_direction_120m":        "wind_dir_120m:d",
    "wind_direction_180m":        "wind_dir_180m:d",
    "weather_code":               "weather_symbol_1h:idx",
    "visibility":                 "visibility:m",
    "freezing_level_height":      "freezing_level:m",
    "precipitation_probability":  "prob_precip_1h:p",
    "precipitation":              "precip_1h:mm",
    "cape":                       "cape:Jkg",
    "boundary_layer_height":      "pbl_height:m",
    "surface_pressure":           "sfc_pressure:hPa",
    "snow_depth":                 "snow_depth:m",
}

# Pressure levels (matches ALL_P_LEVELS from modules/physics.py)
_PRESSURE_LEVELS = [1000, 975, 950, 925, 900, 850, 800, 700, 600, 500,
                    400, 300, 250, 200, 150]


def _build_param_list() -> list[tuple[str, str]]:
    """Builds the full list of (open_meteo_name, meteomatics_param) pairs."""
    pairs = list(_SURFACE_PARAMS.items())
    for p in _PRESSURE_LEVELS:
        pairs.append((f"temperature_{p}hPa",       f"t_{p}hPa:C"))
        pairs.append((f"relative_humidity_{p}hPa", f"relative_humidity_{p}hPa:p"))
        pairs.append((f"geopotential_height_{p}hPa", f"gh_{p}hPa:m"))
        pairs.append((f"wind_speed_{p}hPa",        f"wind_speed_{p}hPa:kn"))
        pairs.append((f"wind_direction_{p}hPa",    f"wind_dir_{p}hPa:d"))
    return pairs


# Parameters that are only available on Meteomatics' bias-corrected blend
# (MIX), not on raw NWP models. Requesting these against ecmwf-ifs, ncep-gfs,
# ncep-hrrr, or ecmwf-aifs causes a 404 that kills the whole batched request
# (Meteomatics has all-or-nothing semantics). Filter these out for raw models.

# Per-model unsupported PRESSURE LEVELS (mapped empirically via the diagnostic
# page on 2026-05-29 against the vectorcheck subscription). The provider's
# blocklist auto-generates the 5 per-level parameter names (t/rh/gh/ws/wd)
# from this so we only have to maintain the level set per model.
_MODEL_MISSING_PRESSURE_LEVELS = {
    "ecmwf-ifs":  [975],
    "ecmwf-aifs": [800, 900, 950, 975],
    "ncep-gfs":   [400, 600, 975],
    "ncep-hrrr":  [975],
    # "mix" has all levels — intentionally omitted
}

# Per-model unsupported SURFACE / DERIVED parameters. These are products that
# require a bias-corrected blend or extra post-processing that raw models
# don't carry. Discovered via the diagnostic page on 2026-05-29.
_MODEL_MISSING_SURFACE_PARAMS = {
    "ecmwf-ifs":  {"weather_symbol_1h:idx", "visibility:m", "pbl_height:m", "prob_precip_1h:p"},
    "ecmwf-aifs": {"weather_symbol_1h:idx", "visibility:m", "pbl_height:m", "prob_precip_1h:p",
                   "cape:Jkg", "freezing_level:m", "snow_depth:m"},
    "ncep-gfs":   {"weather_symbol_1h:idx", "visibility:m", "pbl_height:m", "prob_precip_1h:p"},
    "ncep-hrrr":  {"weather_symbol_1h:idx", "visibility:m", "pbl_height:m", "prob_precip_1h:p"},
    # "mix" supports everything — intentionally omitted
}


# ---------------------------------------------------------------------------
# BELOW-GROUND PRESSURE LEVELS
# ---------------------------------------------------------------------------
# At elevated sites the lowest isobaric surfaces are underground and no NWP
# provider serves them. Meteomatics answers HTTP 404, and because it applies
# all-or-nothing semantics per request that 404 takes down the whole batch.
# Observed at 27.7N 85.3E (Kathmandu, ~1400 m): 1000 hPa and 975 hPa are below
# ground, so gh/t/rh at those levels 404'd. Requesting them was never going to
# work, so we filter them out up front — correct meteorology, and it saves a
# whole 10-parameter batch of quota at every elevated site.
_ELEV_CACHE: dict = {}

# Parameters proven unsupported for a (model, location) — discovered by
# bisection on first encounter, then skipped on every later request so the
# isolation cost is paid once per site, not per page load.
_UNSUPPORTED_CACHE: dict = {}


def _unsupported_key(model_id: str, lat: float, lon: float) -> tuple:
    return (model_id, round(lat, 1), round(lon, 1))


def _isolate_unsupported(creds, validdate, lat, lon, model_id, params,
                         depth: int = 0):
    """Binary-search a 404'ing batch to find exactly which parameters are
    unavailable, keeping everything else.

    Meteomatics applies all-or-nothing semantics per request, so one
    unsupported parameter 404s its whole batch. Discarding the batch wholesale
    also discards the 9 good parameters travelling with it — and if a CORE
    field (temperature, wind) happened to share that batch, the entire
    forecast failed. Observed outside North America (Nepal, Poland, Alaska,
    Manila) where MIX serves a reduced parameter set.

    Returns (payloads, bad_params): payloads from every sub-batch that
    succeeded, and the parameter names that genuinely 404.
    """
    if not params:
        return [], []
    res = _fetch_one_batch(creds, validdate, lat, lon, model_id, params)
    if not res.get("_batch_error"):
        return [res], []
    if res.get("status") != 404:
        return [], []                      # transient — handled elsewhere
    if len(params) == 1 or depth >= 5:
        return [], list(params)
    mid = len(params) // 2
    lp, lb = _isolate_unsupported(creds, validdate, lat, lon, model_id,
                                  params[:mid], depth + 1)
    rp, rb = _isolate_unsupported(creds, validdate, lat, lon, model_id,
                                  params[mid:], depth + 1)
    return lp + rp, lb + rb


def _surface_pressure_hpa(elev_m: float) -> float:
    """ISA surface pressure for a geometric elevation (hPa)."""
    return 1013.25 * (1.0 - 2.25577e-5 * max(0.0, elev_m)) ** 5.25588


def _below_ground_levels(lat: float, lon: float) -> list:
    """Pressure levels that lie under the terrain at this site.

    Uses the cached elevation probe (can_trip=False — never affects the
    circuit). On any failure returns [] so behaviour is unchanged from
    today: request everything and let partial-parameter tolerance cope.
    """
    key = (round(lat, 2), round(lon, 2))
    if key in _ELEV_CACHE:
        elev = _ELEV_CACHE[key]
    else:
        try:
            elev = fetch_meteomatics_elevation(lat, lon)
        except Exception:
            elev = None
        if elev is None:
            return []          # unknown: request everything, cache nothing
        elev = float(elev)
        _ELEV_CACHE[key] = elev
    if elev <= 150.0:          # near sea level — every standard level is valid
        return []
    # Margin calibrated against observed behaviour, NOT theory. At Kathmandu
    # (p_sfc ~856 hPa) Meteomatics served 900/925/950 — extrapolated
    # below-ground values, which NWP output commonly includes — but 404'd
    # 975 and 1000. So the true cutoff is well below the surface, not at it.
    # A 100 hPa margin reproduces that boundary exactly and leaves every
    # Canadian detachment untouched (Cold Lake at 950 hPa drops nothing).
    # Deliberately conservative: under-dropping costs nothing because the
    # partial-parameter tolerance still handles any 404 that slips through,
    # whereas over-dropping would discard data the provider does serve.
    p_sfc = _surface_pressure_hpa(elev)
    return [lv for lv in _PRESSURE_LEVELS if lv > p_sfc + 100.0]


def _build_blocklist_for_model(model: str) -> set:
    """Computes the full set of unsupported Meteomatics parameter names for
    a given model. Combines surface gaps (from _MODEL_MISSING_SURFACE_PARAMS)
    with the auto-generated pressure-level set (from _MODEL_MISSING_PRESSURE_LEVELS).
    """
    block = set(_MODEL_MISSING_SURFACE_PARAMS.get(model, set()))
    for level in _MODEL_MISSING_PRESSURE_LEVELS.get(model, []):
        block.add(f"t_{level}hPa:C")
        block.add(f"relative_humidity_{level}hPa:p")
        block.add(f"gh_{level}hPa:m")
        block.add(f"wind_speed_{level}hPa:kn")
        block.add(f"wind_dir_{level}hPa:d")
    return block


# Pre-compute blocklists once at module load — they don't change per request.
_MODEL_PARAM_BLOCKLIST = {
    model: _build_blocklist_for_model(model)
    for model in ("ecmwf-ifs", "ecmwf-aifs", "ncep-gfs", "ncep-hrrr")
}


def _filter_params_for_model(pairs: list[tuple[str, str]], model: str) -> list[tuple[str, str]]:
    """Removes parameter pairs whose Meteomatics name is in the blocklist
    for the given model. Returns a new list; doesn't mutate the input."""
    block = _MODEL_PARAM_BLOCKLIST.get(model, set())
    if not block:
        return pairs
    return [(om, mm) for (om, mm) in pairs if mm not in block]


# =============================================================================
# WEATHER SYMBOL TRANSLATION
# =============================================================================
# Meteomatics weather_symbol_1h:idx is NOT a WMO code. ARMS' hazard logic in
# modules/hazard_logic.py is written against WMO codes, so we translate.
#
# Vendor table (Meteomatics "General Weather State", checked 2026-11-25:
# https://meteomatics.com/en/api/available-parameters/weather-parameter/general-weather-state)
#   0 symbol could not be determined
#   1 cloudless        2 few clouds        3 partly cloudy     4 cloudy
#   5 rain             6 rain and snow     7 snow              8 rain showers
#   9 snow showers    10 rain+snow showers 11 light fog (mist) 12 dense fog
#  13 freezing rain   14 thunderstorms    15 drizzle          16 sandstorm
# Night symbols are day + 100 (101-116). Index 0 is the same day and night.
#
# The previous table (2026-05-28 to 2026-11-25) was not the vendor's: 24 of
# 33 codes were wrong (rain read as overcast, freezing rain as snow,
# thunderstorms as heavy snow) and every night symbol above 105 read clear.
#
# 62 and 83 are WMO 4677 "rain and snow" codes; 31 is WMO sandstorm. They are
# added to hazard_logic so they display and count as liquid precipitation.
_METEOMATICS_DAY_TO_WMO = {
    1:  0,    # cloudless
    2:  1,    # few clouds
    3:  2,    # partly cloudy
    4:  3,    # cloudy
    5:  63,   # rain
    6:  62,   # rain and snow
    7:  73,   # snow
    8:  81,   # rain showers
    9:  85,   # snow showers
    10: 83,   # rain and snow showers
    11: 45,   # light fog (mist)
    12: 45,   # dense fog
    13: 66,   # freezing rain
    14: 95,   # thunderstorms
    15: 53,   # drizzle
    16: 31,   # sandstorm
}
_METEOMATICS_TO_WMO = dict(_METEOMATICS_DAY_TO_WMO)
_METEOMATICS_TO_WMO.update({k + 100: v for k, v in _METEOMATICS_DAY_TO_WMO.items()})


def _meteomatics_symbol_to_wmo(idx: Optional[float]) -> int:
    """Translates a Meteomatics weather_symbol_1h:idx value into a WMO code
    that ARMS' downstream hazard logic understands. Unknown / null values
    return 0 (no significant weather)."""
    if idx is None:
        return 0
    try:
        return _METEOMATICS_TO_WMO.get(int(idx), 0)
    except (TypeError, ValueError):
        return 0


# =============================================================================
# CREDENTIALS
# =============================================================================

def _get_credentials() -> Optional[tuple]:
    """Returns (user, password) tuple from secrets.toml, or None if not set."""
    try:
        user = st.secrets["meteomatics"]["user"]
        pwd = st.secrets["meteomatics"]["password"]
        if user and pwd:
            return (user, pwd)
    except (KeyError, FileNotFoundError, AttributeError):
        return None
    return None


def has_credentials() -> bool:
    """Quick check for sidebar coverage gating."""
    return _get_credentials() is not None


# =============================================================================
# ELEVATION (one-shot per lat/lon, cached forever)
# =============================================================================
# Module-level cache keyed by (lat, lon) rounded to 2 decimal places (~1.1 km).
# Elevation never changes for a given coordinate so we keep it forever and
# never invalidate.
_ELEVATION_CACHE: dict = {}


def fetch_meteomatics_elevation(lat: float, lon: float):
    """Returns ground elevation in metres at (lat, lon) using Meteomatics'
    `elevation:m` parameter. Costs 1 quota unit per unique location.
    Cached at module level so each (lat, lon) is only queried once per
    process lifetime.

    Returns None on any failure, and a failure is NEVER cached (2026-12-01).
    Before, a failed lookup stored 0.0 for the life of the process: the site
    read as sea level and every AGL height on Meteomatics models became MSL
    until a restart.
    """
    creds = _get_credentials()
    if creds is None:
        return None
    key = (round(lat, 2), round(lon, 2))
    if key in _ELEVATION_CACHE:
        return _ELEVATION_CACHE[key]

    # elevation:m is time-invariant — use a single arbitrary timestamp.
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    timestamp = now.strftime('%Y-%m-%dT%H:%M:%SZ')
    url = f"{METEOMATICS_BASE}/{timestamp}/elevation:m/{lat:.4f},{lon:.4f}/json"
    try:
        payload = _mm_fetch_json(url, timeout=5, retries=1, basic_auth=creds, can_trip=False)
        data = payload.get("data") or []
        if data and data[0].get("coordinates"):
            dates = data[0]["coordinates"][0].get("dates") or []
            if dates:
                val = dates[0].get("value")
                if isinstance(val, (int, float)) and val not in MM_RESERVED_VALUES:
                    elev = float(val)
                    _ELEVATION_CACHE[key] = elev
                    return elev
    except HttpFetchError as e:
        logger.info("Meteomatics elevation fetch failed for (%s, %s): %s", lat, lon, e)
    except Exception as e:                                  # circuit open, etc.
        logger.info("Meteomatics elevation unavailable for (%s, %s): %s", lat, lon, e)
    return None


# =============================================================================
# STATION-KEYED FETCHES (mm-mos forecasts + mix-obs observations)
# =============================================================================
# Both endpoints are keyed by station ID (e.g. "metar_CYBN") rather than by
# lat/lon. The dispatcher resolves coordinates to the nearest ICAO and passes
# the formatted station_id here.

# Surface parameter list for MOS and station obs — matches the 8 surface vars
# the ensemble + scorecard scoring uses. Fits in one batch (under the 10-param
# cap), so each call costs 1 quota unit's worth of parameter-locations.
_STATION_PARAMS_8 = [
    "t_2m:C", "relative_humidity_2m:p",
    "wind_speed_10m:kn", "wind_dir_10m:d", "wind_gusts_10m_1h:kn",
    "sfc_pressure:hPa", "msl_pressure:hPa", "weather_symbol_1h:idx",
]

# Observation-side: METAR-style stations don't always report sfc_pressure
# under that exact name (some report only msl_pressure). We keep both in the
# request and let the response say what's available.


def fetch_meteomatics_mos(station_id: str, hours_ahead: int = 96) -> dict:
    """Fetches MOS (Model Output Statistics) forecast for a single station.

    MOS is a statistical post-processing that ties NWP output to historical
    observations at the station — typically 10-30% better than raw NWP for
    surface variables at recurrent stations. Updated every 30 minutes,
    15-day lead, 1-hour resolution.

    Args:
        station_id:  Meteomatics station identifier — typically formatted as
                     "metar_<icao>" (e.g. "metar_CYBN") or "wmo_<id>".
        hours_ahead: forecast horizon. Default 96h to match ensemble.

    Returns:
        Open-Meteo-shaped dict with "hourly", "hourly_units", "_provider",
        "_model" keys. Or {"error": True, "message": ...} on failure.
        Returns a soft-fail (error=True) when the station has no MOS
        coverage — the dispatcher treats that as model-out-of-coverage and
        the dashboard shows it as UNAVAILABLE.
    """
    creds = _get_credentials()
    if creds is None:
        return {"error": True, "message": "Meteomatics credentials missing",
                "_provider": "meteomatics-mos"}

    if not station_id or not isinstance(station_id, str):
        return {"error": True, "message": "Invalid station_id",
                "_provider": "meteomatics-mos"}

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    end = now + timedelta(hours=hours_ahead)
    validdate = f"{now.strftime('%Y-%m-%dT%H:%M:%SZ')}--{end.strftime('%Y-%m-%dT%H:%M:%SZ')}:PT1H"

    param_str = ",".join(_STATION_PARAMS_8)
    url = (f"{METEOMATICS_BASE}/{validdate}/{param_str}/{station_id}"
           f"/json?source=mm-mos")
    try:
        payload = _mm_fetch_json(url, timeout=DEFAULT_TIMEOUT_S, retries=1,
                              basic_auth=creds)
    except HttpFetchError as e:
        msg = e.message
        # 404 here means "this station has no MOS forecast available" — soft
        # failure, not an error. Same shape returned so callers can detect.
        if e.status == 404:
            msg = f"No MOS forecast available for station {station_id}"
        elif e.status == 401:
            msg = "Meteomatics authentication failed"
        elif e.status == 402:
            msg = "Meteomatics quota exceeded"
        return {"error": True, "message": msg, "status": e.status,
                "_provider": "meteomatics-mos"}

    # Translate to Open-Meteo shape using the same translator the forecast
    # path uses. Need the om-name list for the 8 station params.
    om_names_for_station = [
        "temperature_2m", "relative_humidity_2m",
        "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m",
        "surface_pressure", "msl_pressure", "weather_code",
    ]
    try:
        translated = _translate_to_open_meteo_shape(payload, om_names_for_station)
    except Exception as e:
        logger.exception("MOS translation failed")
        return {"error": True, "message": f"MOS response translation failed: {e}",
                "_provider": "meteomatics-mos"}

    translated["_provider"] = "meteomatics-mos"
    translated["_model"] = "mm-mos"
    translated["_station_id"] = station_id
    translated["_run_info"] = _extract_run_info(payload)
    return translated


def fetch_meteomatics_station_obs(station_id: str, hours_back: int = 24) -> list:
    """Fetches the past N hours of station observations via mix-obs.

    Used as a fallback for the scorecard's METAR ground-truth when
    AviationWeather.gov returns nothing (non-airport sites, outside CONUS,
    or coverage gaps).

    Args:
        station_id:  Meteomatics station identifier (e.g. "metar_CYBN")
        hours_back:  how far back to fetch. Default 24h.

    Returns:
        List of observation dicts matching the scorecard's METAR shape:
            {"time": datetime, "wind_kt": float|None, "wind_dir": float|None,
             "gust_kt": float|None, "temp_c": float|None,
             "pressure_hpa": float|None, "station_id": str}
        Empty list on any failure.
    """
    creds = _get_credentials()
    if creds is None or not station_id:
        return []

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(hours=hours_back)
    validdate = f"{start.strftime('%Y-%m-%dT%H:%M:%SZ')}--{now.strftime('%Y-%m-%dT%H:%M:%SZ')}:PT1H"

    # Use on_invalid=fill_with_invalid so missing observation hours come back
    # as -999 rather than failing the whole request. We translate -999 → None
    # in the parsing below.
    param_str = ",".join(_STATION_PARAMS_8)
    url = (f"{METEOMATICS_BASE}/{validdate}/{param_str}/{station_id}"
           f"/json?source=mix-obs&on_invalid=fill_with_invalid")
    try:
        payload = _mm_fetch_json(url, timeout=DEFAULT_TIMEOUT_S, retries=1,
                              basic_auth=creds)
    except HttpFetchError as e:
        logger.info("mix-obs fetch failed for %s: %s", station_id, e)
        return []

    # Build per-timestamp observation dicts. Meteomatics returns one block per
    # parameter, each with the same time grid.
    by_param: dict = {}
    times_iso: list = []
    for block in (payload.get("data") or []):
        coords = block.get("coordinates") or []
        if not coords:
            continue
        dates = coords[0].get("dates") or []
        if not dates:
            continue
        by_param[block.get("parameter")] = dates
        if not times_iso:
            times_iso = [d["date"] for d in dates]

    if not times_iso:
        return []

    def _val(mm_key: str, idx: int):
        """Pulls a value at index idx for parameter mm_key. Returns None on
        sentinel (-999), missing, or unparseable."""
        dates = by_param.get(mm_key)
        if not dates or idx >= len(dates):
            return None
        v = dates[idx].get("value")
        if v is None:
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        # Meteomatics sentinel for missing data
        if f <= -998.0:
            return None
        return f

    obs_list = []
    for i, t_str in enumerate(times_iso):
        try:
            t = datetime.fromisoformat(t_str.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        # Prefer MSL pressure (sea-level-adjusted) — METAR altim is also MSL-
        # adjusted, so this gives apples-to-apples pressure comparison in the
        # scorecard. Fall back to surface pressure if MSL isn't reported by
        # this station type (rare).
        msl_p = _val("msl_pressure:hPa", i)
        if msl_p is None:
            msl_p = _val("sfc_pressure:hPa", i)
        obs_list.append({
            "time":          t,
            "station_id":    station_id,
            "wind_kt":       _val("wind_speed_10m:kn", i),
            "wind_dir":      _val("wind_dir_10m:d", i),
            "gust_kt":       _val("wind_gusts_10m_1h:kn", i),
            "temp_c":        _val("t_2m:C", i),
            "pressure_hpa":  msl_p,
            "_source":       "meteomatics-obs",
        })
    return obs_list


# =============================================================================
# STATION CATALOG (find_station) — discover all observation stations in radius
# =============================================================================
# Meteomatics' find_station endpoint returns the catalog of indexed stations
# at a given location. Categories include METAR airports, WMO synoptic
# stations, marine buoys (C-MAN, AMDA), Swiss MeteoSwiss (MCH), and
# regional cooperative observer networks. Adding non-METAR stations to the
# scorecard's verification expands the ground-truth sample beyond what
# AviationWeather.gov provides.

# Category -> quality weight mapping. METAR and WMO synoptic stations are
# professionally quality-controlled and weighted equally. Marine stations
# have different exposure (water temp influence, anemometer height) so
# they're discounted. Cooperative observer networks have variable quality
# and get the largest discount.
_STATION_QUALITY_WEIGHTS = {
    "METAR":     1.0,
    "SYNOP":     1.0,
    "WMO":       1.0,
    "AMDA":      0.7,    # marine
    "C-MAN":     0.7,    # marine
    "MCH":       0.9,    # MeteoSwiss — professional but different network
    "COOP":      0.5,
    "DEFAULT":   0.6,    # anything else — moderate discount
}


def _quality_weight_for_category(category: str) -> float:
    """Maps a Meteomatics station category string to a quality weight.
    Tolerant to case variation and partial matches."""
    if not category:
        return _STATION_QUALITY_WEIGHTS["DEFAULT"]
    upper = category.upper()
    for tag, weight in _STATION_QUALITY_WEIGHTS.items():
        if tag in upper:
            return weight
    return _STATION_QUALITY_WEIGHTS["DEFAULT"]


def fetch_meteomatics_find_station(
    lat: float,
    lon: float,
    radius_km: float = 75.0,
    source: str = "mix-obs",
    limit: int = 30,
) -> list:
    """Discovers all observation stations within radius_km of (lat, lon)
    using Meteomatics' find_station catalog.

    Args:
        lat, lon:    center coordinates
        radius_km:   search radius
        source:      "mix-obs" for station observations (default), or
                     "mm-mos" for MOS-supported stations
        limit:       max stations to return (Meteomatics defaults to ~50;
                     we cap lower to keep verification quota manageable)

    Returns:
        List of dicts with keys:
            station_id    — Meteomatics station identifier (use directly in
                            fetch_meteomatics_station_obs)
            category      — station type/category from catalog
            name          — station display name
            lat, lon      — station coordinates
            elevation     — station elevation in metres
            distance_km   — great-circle distance from query point
            quality_weight — derived from category, used in MAE aggregation
        Empty list on any failure (credentials missing, API error, etc).
    """
    creds = _get_credentials()
    if creds is None:
        return []

    # find_station returns CSV by default. Limit results by location radius
    # via lat/lon distance filtering done client-side since the endpoint
    # uses bounding boxes rather than radii.
    url = (f"{METEOMATICS_BASE}/find_station"
           f"?location={lat:.4f},{lon:.4f}"
           f"&source={source}")
    try:
        # find_station returns CSV, not JSON — bypass the JSON parser
        from modules.http_client import fetch_text, HttpFetchError as _HFE
        try:
            raw = fetch_text(url, timeout=DEFAULT_TIMEOUT_S, retries=1, basic_auth=creds)
        except _HFE as e:
            logger.info("find_station fetch failed: %s", e)
            return []
    except ImportError:
        # Fallback if fetch_text isn't available — use urllib directly
        import urllib.request, urllib.error, base64
        user, pw = creds
        auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
        req = urllib.request.Request(url, headers={
            "Authorization": f"Basic {auth}",
            "User-Agent": "VectorCheck-ARMS/2.7",
            "Accept": "text/csv",
        })
        try:
            with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT_S) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except Exception as e:
            logger.info("find_station urllib fetch failed: %s", e)
            return []

    if not raw or not raw.strip():
        return []

    # Parse the CSV. Meteomatics uses semicolon-separated values.
    # Columns: Station Category;Station Type;ID Hash;WMO ID;Alternative IDs;
    #          Name;Location Lat,Lon;Elevation;Start Date;End Date;
    #          Horizontal Distance;Vertical Distance;Effective Distance
    #
    # Wrap parsing in a top-level guard so any unexpected CSV format issue
    # returns an empty list rather than propagating an exception that would
    # surface in the UI as a confusing "error" badge.
    try:
        import csv
        import io
        stations: list = []
        reader = csv.reader(io.StringIO(raw), delimiter=";")
        rows = list(reader)
        if len(rows) < 2:
            return []   # header only, no data

        header = [h.strip() for h in rows[0]]
        def _col_idx(name: str) -> int:
            for i, h in enumerate(header):
                if name.lower() in h.lower():
                    return i
            return -1

        cat_i = _col_idx("category")
        type_i = _col_idx("type")
        wmo_i = _col_idx("wmo")
        alt_i = _col_idx("alternative")
        name_i = _col_idx("name")
        loc_i = _col_idx("location")
        elev_i = _col_idx("elevation")
        dist_i = _col_idx("horizontal distance")

        # Detect whether Meteomatics returns lat,lon as one combined column
        # (e.g. "44.12,-77.53") or as two separate semicolon-delimited columns.
        # The header shows "Location Lat,Lon" as one column but data rows can
        # use either form. We probe a sample data row to figure out which.
        location_split_into_two = False
        if loc_i >= 0:
            for probe_row in rows[1:]:
                if not any(probe_row) or len(probe_row) < loc_i + 1:
                    continue
                probe_val = probe_row[loc_i].strip()
                if "," in probe_val:
                    location_split_into_two = False
                    break
                try:
                    _v1 = float(probe_val)
                    _v2 = float(probe_row[loc_i + 1].strip())
                    if -90 <= _v1 <= 90 and -180 <= _v2 <= 180:
                        location_split_into_two = True
                        # Elev/dist column positions shift right by one
                        if elev_i >= 0:
                            elev_i += 1
                        if dist_i >= 0:
                            dist_i += 1
                        break
                except (ValueError, IndexError):
                    continue

        for row in rows[1:]:
            if len(row) < 6 or not any(row):
                continue

            # Station identifier. Prefer WMO ID where available; fall back
            # to first Alternative ID (often the METAR/ICAO code).
            wmo_id = row[wmo_i].strip() if wmo_i >= 0 and wmo_i < len(row) else ""
            alt_ids = row[alt_i].strip() if alt_i >= 0 and alt_i < len(row) else ""
            if wmo_id and wmo_id.isdigit():
                station_id = f"wmo_{wmo_id}"
            elif alt_ids:
                first_alt = alt_ids.split(",")[0].strip()
                if first_alt and len(first_alt) == 4 and first_alt.isalnum():
                    station_id = f"metar_{first_alt}"
                else:
                    station_id = first_alt
            else:
                continue   # no usable identifier

            # Parse lat,lon — handles both combined-column and split-column forms
            s_lat, s_lon = None, None
            if loc_i >= 0 and loc_i < len(row):
                if location_split_into_two:
                    if loc_i + 1 < len(row):
                        try:
                            s_lat = float(row[loc_i].strip())
                            s_lon = float(row[loc_i + 1].strip())
                        except (ValueError, IndexError):
                            pass
                else:
                    loc_str = row[loc_i].strip()
                    if "," in loc_str:
                        try:
                            parts = loc_str.split(",")
                            s_lat = float(parts[0])
                            s_lon = float(parts[1])
                        except (ValueError, IndexError):
                            pass
            if s_lat is None or s_lon is None:
                continue

            # Compute distance via haversine (don't trust the API's distance
            # column — units have varied across Meteomatics API versions)
            R = 6371.0
            lat1, lat2 = math.radians(lat), math.radians(s_lat)
            dlat = lat2 - lat1
            dlon = math.radians(s_lon - lon)
            a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
            d_km = 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))

            if d_km > radius_km:
                continue

            category = row[cat_i].strip() if cat_i >= 0 and cat_i < len(row) else ""
            station_type = row[type_i].strip() if type_i >= 0 and type_i < len(row) else ""
            name = row[name_i].strip() if name_i >= 0 and name_i < len(row) else ""
            try:
                elevation = float(row[elev_i]) if elev_i >= 0 and elev_i < len(row) and row[elev_i].strip() else None
            except ValueError:
                elevation = None

            quality = _quality_weight_for_category(category or station_type)

            stations.append({
                "station_id":     station_id,
                "category":       category,
                "type":           station_type,
                "name":           name,
                "lat":            s_lat,
                "lon":            s_lon,
                "elevation":      elevation,
                "distance_km":    d_km,
                "quality_weight": quality,
            })

        stations.sort(key=lambda s: s["distance_km"])
        return stations[:limit]
    except Exception as e:
        # Any parsing failure — log and return empty so the caller sees
        # "catalog_empty" rather than a propagating exception that would
        # show "Non-METAR: error" in the dashboard.
        logger.warning("find_station parse failed: %s (raw[:200]=%r)",
                        e, raw[:200] if raw else "")
        return []


# =============================================================================
# FETCH (with subscription-aware batching)
# =============================================================================
# Meteomatics trial subscriptions cap requests at 10 parameters each, so we
# split the 95-parameter ARMS request into 10 sub-requests of <=10 params,
# fire them in parallel, and stitch the responses back into one Open-Meteo-
# shaped dict. Commercial subscriptions allow much higher param counts; the
# cap could be lifted by setting METEOMATICS_BATCH_SIZE higher and the rest
# of the logic still works (one big batch instead of ten small ones).

# Trial-tier hard cap on parameters per request. Verified empirically via the
# diagnostic page on 2026-05-29: requests with 11+ parameters return HTTP 403
# with body "Your subscription allows requests with maximal 10 parameters."
METEOMATICS_BATCH_SIZE = 10


def _chunked(items: list, n: int) -> list[list]:
    """Splits `items` into chunks of size <= n."""
    return [items[i:i + n] for i in range(0, len(items), n)]


def _fetch_one_batch(
    creds: tuple,
    validdate: str,
    lat: float,
    lon: float,
    model_id: str,
    mm_params: list[str],
) -> dict:
    """Fetches one Meteomatics sub-request. Returns either the parsed JSON
    payload or an error dict shaped like {"error": True, "message": ...}.

    Internal use only. Multiple of these are fired in parallel by
    fetch_meteomatics_forecast and merged into a single Open-Meteo-shaped
    response.
    """
    param_str = ",".join(mm_params)
    # source= is the documented selector; verified equal to model= for MIX
    # on the VCAG account by the 2026-12-01 self-test.
    url = f"{METEOMATICS_BASE}/{validdate}/{param_str}/{lat:.4f},{lon:.4f}/json?source={model_id}"
    try:
        # can_trip=False: a single batch must NEVER open the circuit while the
        # other batches of the SAME forecast are still in flight. Previously
        # one transient batch failure opened the breaker, and the remaining
        # batches then fail-fast with MeteomaticsCircuitOpen — converting one
        # hiccup into a guaranteed total forecast failure. The breaker is now
        # armed once, at the forecast level, only if every retry has failed.
        return _mm_fetch_json(
            url,
            timeout=DEFAULT_TIMEOUT_S,
            retries=1,
            basic_auth=creds,
            can_trip=False,
        )
    except MeteomaticsCircuitOpen as e:
        return {
            "_batch_error": True,
            "message": str(e),
            "status": None,
        }
    except HttpFetchError as e:
        return {
            "_batch_error": True,
            "message": e.message,
            "status": e.status,
        }


def fetch_meteomatics_forecast(
    lat: float,
    lon: float,
    model: str = "mix",
    hours_ahead: int = 72,
) -> dict:
    """Fetches a forecast from Meteomatics and returns it in Open-Meteo response shape.

    Internally splits the 95-parameter request into batches of <=10 parameters
    (subscription cap) and fires them in parallel via ThreadPoolExecutor. All
    batches share the same validdate so their time grids are byte-identical
    and can be merged trivially.

    Args:
        lat, lon:     site coordinates
        model:        Meteomatics model identifier (key from METEOMATICS_MODELS)
        hours_ahead:  forecast horizon in hours

    Returns:
        dict with keys:
            "hourly":       {"time": [...], "temperature_2m": [...], ...}
            "hourly_units": {"wind_speed_10m": "kn", "temperature_2m": "°C", ...}
            "elevation":    None (caller resolves elevation separately)
            "_run_info":    {run_cycle_z, run_date, age_hours} or {}
            "_provider":    "meteomatics"
            "_model":       the model id used
            "_batches":     dict {"count": int, "elapsed_ms": int} for instrumentation
        On any single-batch failure returns {"error": True, "message": str,
        "_provider": "meteomatics"} — partial failures are treated as total
        failures so the dashboard never renders with phantom-gap data.
    """
    creds = _get_credentials()
    if creds is None:
        return {
            "error": True,
            "message": "Meteomatics credentials not configured in secrets.toml",
            "_provider": "meteomatics",
        }

    if model not in METEOMATICS_MODELS:
        return {
            "error": True,
            "message": f"Unknown Meteomatics model: {model}",
            "_provider": "meteomatics",
        }

    # Never ask past a model's published lead time (Meteomatics "Models and
    # Data Sources"). Asking 72 h of a 48 h model risks a whole-request 404
    # (docs: 404 = temporal availability), which the bisection would then
    # misread as every parameter being unsupported at this site.
    hours_ahead = min(hours_ahead, MM_MAX_LEAD_HOURS.get(model, hours_ahead))

    # Build validdate range — hourly steps. Round start to top of current hour
    # so cache keys are stable within a clock hour.
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    end = now + timedelta(hours=hours_ahead)
    validdate = f"{now.strftime('%Y-%m-%dT%H:%M:%SZ')}--{end.strftime('%Y-%m-%dT%H:%M:%SZ')}:PT1H"

    # Build parameter list and split into batches. For non-MIX models, filter
    # out parameters that the model doesn't support (blend-only derived
    # parameters like weather_symbol_1h:idx and visibility:m). Meteomatics
    # returns 404 for the whole request if any single param is unsupported,
    # so we have to know in advance — see _MODEL_PARAM_BLOCKLIST.
    model_id = METEOMATICS_MODELS[model]
    pairs = _filter_params_for_model(_build_param_list(), model_id)
    om_names = [p[0] for p in pairs]
    mm_params_all = [p[1] for p in pairs]
    # Drop isobaric levels that are under the terrain at this site before
    # batching — they can only ever 404.
    _bg_levels = _below_ground_levels(lat, lon)
    if _bg_levels:
        _bg_names = set()
        for _lv in _bg_levels:
            _bg_names.update({
                f"t_{_lv}hPa:C", f"relative_humidity_{_lv}hPa:p",
                f"gh_{_lv}hPa:m", f"wind_speed_{_lv}hPa:kn",
                f"wind_dir_{_lv}hPa:d",
            })
        _before = len(mm_params_all)
        mm_params_all = [p for p in mm_params_all if p not in _bg_names]
        logger.info("Below-ground levels at %.3f,%.3f: %s — dropped %d params",
                    lat, lon, _bg_levels, _before - len(mm_params_all))

    # Skip parameters already proven unsupported here (cached from a prior
    # bisection) — avoids re-discovering the same 404s on every page load.
    _known_bad = set(_UNSUPPORTED_CACHE.get(
        _unsupported_key(model_id, lat, lon), []))
    if _known_bad:
        mm_params_all = [p for p in mm_params_all if p not in _known_bad]

    batches = _chunked(mm_params_all, METEOMATICS_BATCH_SIZE)

    # Fire all batches in parallel
    import time as _time
    from concurrent.futures import ThreadPoolExecutor

    t0 = _time.time()
    # max_workers matches the concurrency gate — queueing 10 threads on a
    # 3-permit semaphore just burns threads waiting.
    with ThreadPoolExecutor(max_workers=min(len(batches), 3)) as executor:
        futures = [
            executor.submit(_fetch_one_batch, creds, validdate, lat, lon, model_id, batch)
            for batch in batches
        ]
        results = [f.result() for f in futures]

    # SECOND PASS — retry only the batches that failed, sequentially, once.
    # A 95-parameter forecast is 10 batches; at cold start (every deploy) the
    # ensemble and scorecard fire simultaneously, so the chance that at least
    # one batch hits a transient hiccup is high — and an all-or-nothing merge
    # turned that single hiccup into "Meteomatics unavailable". This pass is
    # purely additive: it can only convert a failure into a success.
    # 404 is deterministic (parameter genuinely not served for this model at
    # this location) — retrying it just burns quota. Only transient classes
    # (network/5xx/429) are worth a second attempt.
    # 429 is "limits of license reached" (Meteomatics docs): retrying it a
    # third of a second later only spends more of the contract budget.
    _failed_idx = [i for i, r in enumerate(results)
                   if r.get("_batch_error") and r.get("status") not in (404, 429)]
    if _failed_idx and len(_failed_idx) < len(batches):
        logger.info("Meteomatics: retrying %d/%d failed batches sequentially",
                    len(_failed_idx), len(batches))
        for i in _failed_idx:
            _time.sleep(0.35)
            retry = _fetch_one_batch(creds, validdate, lat, lon, model_id,
                                     batches[i])
            if not retry.get("_batch_error"):
                results[i] = retry
    elapsed_ms = int((_time.time() - t0) * 1000)

    # If ANY batch failed, return a single error (no partial-success rendering).
    # The first batch failure is the most informative; subsequent failures are
    # often cascading downstream effects.
    # ---- PARTIAL-PARAMETER TOLERANCE -------------------------------------
    # A 404 from Meteomatics means "this parameter set isn't available for
    # this model at this location" — the SERVICE IS HEALTHY. Meteomatics
    # applies all-or-nothing semantics per request, so one unsupported
    # parameter 404s its whole batch. Previously that killed the entire
    # forecast and raised a false "Meteomatics unavailable" outage banner
    # (observed at 27.7N 85.3E, where MIX doesn't serve the full 95-parameter
    # set). We now drop only the unavailable batches and render the forecast
    # from what IS served, provided the operational core survives.
    _CORE_PARAMS = ("temperature_2m", "wind_speed_10m", "wind_direction_10m")
    _dropped_params: list = []
    _404_idx = [i for i, r in enumerate(results)
                if r.get("_batch_error") and r.get("status") == 404]
    if _404_idx:
        _recovered = []
        for i in _404_idx:
            _ok_payloads, _bad = _isolate_unsupported(
                creds, validdate, lat, lon, model_id, list(batches[i]))
            _recovered.extend(_ok_payloads)
            _dropped_params.extend(_bad)
        results = [r for i, r in enumerate(results) if i not in _404_idx]
        results.extend(_recovered)
        # Remember for this site so the bisection cost is paid once.
        if _dropped_params:
            _k = _unsupported_key(model_id, lat, lon)
            _UNSUPPORTED_CACHE[_k] = sorted(
                set(_UNSUPPORTED_CACHE.get(_k, [])) | set(_dropped_params))
        logger.info(
            "Meteomatics: isolated %d unsupported parameter(s) at %.4f,%.4f "
            "(%d batch 404s) — kept every other parameter",
            len(_dropped_params), lat, lon, len(_404_idx))

    for r in results:
        if r.get("_batch_error"):
            msg = r.get("message") or "unknown error"
            status = r.get("status")
            if status == 401:
                msg = "Meteomatics authentication failed — credentials may be invalid or expired."
            elif status == 402:
                msg = ("Meteomatics answered HTTP 402 Payment Required: account or "
                       "licence state. Check the subscription.")
            elif status == 403:
                # Reword to be specific about the trial-cap case since that's
                # the most likely 403 with batching in place.
                msg = (f"Meteomatics rejected the request (HTTP 403): {msg}. "
                       "Verify the subscription tier supports the requested data.")
            elif status == 429:
                msg = ("Meteomatics answered HTTP 429: limits of the licence reached "
                       "(contract query budget). Check usage in Diagnostics.")
            elif status == 404:
                msg = ("Meteomatics answered HTTP 404 for model "
                       f"'{model_id}' at {lat:.3f},{lon:.3f}: temporal or spatial "
                       "availability of the model (time range, domain or "
                       "parameter). The service is up.")
            elif status and 500 <= status < 600:
                msg = f"Meteomatics server error (HTTP {status}) — service may be degraded."
            logger.warning("Meteomatics batch failed after retry: %s", msg)
            # Forecast-level breaker arming: only for genuine unreachability
            # (status None = network/timeout, or 5xx). A 4xx means the service
            # answered and must not open the circuit.
            if status is None or (isinstance(status, int) and 500 <= status < 600):
                mm_record_failure()
            return {
                "error": True,
                "message": msg,
                "status": status,
                "_provider": "meteomatics",
            }

    # Merge — every batch payload has the same time grid (same validdate),
    # so we just collect all data[i] blocks from each into one big list and
    # hand it to the existing translator unchanged.
    merged_data: list = []
    date_generated: Optional[str] = None
    for r in results:
        merged_data.extend(r.get("data") or [])
        # Capture the dateGenerated from the first successful batch — they
        # should all be within seconds of each other.
        if date_generated is None:
            date_generated = r.get("dateGenerated")

    merged_payload = {
        "data": merged_data,
        "dateGenerated": date_generated,
    }

    # Translate response shape
    try:
        translated = _translate_to_open_meteo_shape(merged_payload, om_names)
    except Exception as e:
        logger.exception("Meteomatics translation failed")
        return {
            "error": True,
            "message": f"Meteomatics response translation failed: {e}",
            "_provider": "meteomatics",
        }

    # Augment with metadata
    translated["_provider"] = "meteomatics"
    translated["_model"] = model
    translated["_run_info"] = _extract_run_info(merged_payload)
    translated["_batches"] = {"count": len(batches), "elapsed_ms": elapsed_ms}
    # Core-parameter guard: a partial render is only acceptable if the
    # operational essentials survived. Otherwise fail honestly.
    if _dropped_params:
        _h = translated.get("hourly") or {}
        _missing_core = [p for p in _CORE_PARAMS if not _h.get(p)]
        if _missing_core:
            return {
                "error": True,
                "message": ("Meteomatics did not return core parameters "
                            f"({', '.join(_missing_core)}) for model '{model_id}' "
                            f"at {lat:.3f},{lon:.3f} — data coverage limit."),
                "status": 404,
                "_provider": "meteomatics",
            }
        translated["_partial_params"] = sorted(set(_dropped_params))
    return translated


# Meteomatics reserved values (docs, "Reserved Values"): -999 data not
# available, -888 / -777 parameter-specific, -666 data not applicable. Before
# 2026-12-01 the forecast translator passed them through as data, so a -999
# wind read as a real (calm-side) value and never reached the NO DATA gate.
MM_RESERVED_VALUES = (-999, -888, -777, -666)


def _clean_reserved(v):
    """None for a Meteomatics reserved value, otherwise the value unchanged."""
    if isinstance(v, (int, float)) and v in MM_RESERVED_VALUES:
        return None
    return v


def _translate_to_open_meteo_shape(payload: dict, om_names: list[str]) -> dict:
    """Converts Meteomatics' per-parameter-array response into Open-Meteo's
    flat parallel-arrays shape.

    Meteomatics:
        {
          "data": [
            {"parameter": "t_2m:C", "coordinates": [
                {"lat": ..., "lon": ..., "dates": [{"date": "...", "value": ...}, ...]}
            ]},
            ...
          ]
        }

    Open-Meteo:
        {
          "hourly": {
            "time": ["2026-05-29T00:00", ...],
            "temperature_2m": [14.3, 13.8, ...],
            ...
          },
          "hourly_units": {"temperature_2m": "°C", "wind_speed_10m": "kn", ...}
        }
    """
    data = payload.get("data") or []
    if not data:
        raise ValueError("Empty data array from Meteomatics")

    # Build a lookup from Meteomatics parameter expression → its date/value list
    # Order matters: we expect data[i].parameter to match the requested list,
    # but Meteomatics doesn't guarantee order, so we use a dict.
    mm_pairs = dict(_build_param_list())   # om_name → mm_param
    om_to_mm = {om: mm for om, mm in mm_pairs.items() if om in om_names}

    # Build reverse map for the actual response
    response_by_param: dict[str, list] = {}
    times_source: list[str] = []
    for block in data:
        mm_param = block.get("parameter")
        coords = block.get("coordinates") or []
        if not mm_param or not coords:
            continue
        # We requested a single coordinate so coords[0] is our point
        dates_arr = coords[0].get("dates") or []
        if not dates_arr:
            continue
        response_by_param[mm_param] = dates_arr
        if not times_source:
            times_source = [d["date"] for d in dates_arr]

    if not times_source:
        raise ValueError("No time series data in Meteomatics response")

    # Open-Meteo emits times like "2026-05-29T00:00" (no seconds, no Z) when
    # &timezone=UTC. Normalize Meteomatics' "2026-05-29T00:00:00Z" to the
    # same format so downstream string-based time matching keeps working.
    def _normalize_time(t: str) -> str:
        # Strip trailing Z and seconds — keep "YYYY-MM-DDTHH:MM"
        if t.endswith("Z"):
            t = t[:-1]
        if len(t) >= 16:
            return t[:16]
        return t

    times_normalized = [_normalize_time(t) for t in times_source]

    # Build the hourly dict, filling in lists in the order of the requested om_names
    hourly: dict = {"time": times_normalized}
    hourly_units: dict = {}

    # Unit map for the synthesized hourly_units dict (matches Open-Meteo's
    # display labels so the wind-unit detector at app.py treats things uniformly)
    UNIT_LABELS = {
        ":C": "°C", ":K": "K", ":F": "°F",
        ":p": "%", ":hPa": "hPa", ":Pa": "Pa",
        ":m": "m", ":km": "km", ":ft": "ft",
        ":mm": "mm", ":kn": "kn", ":ms": "m/s", ":kmh": "km/h", ":mph": "mph",
        ":d": "°", ":idx": "wmo", ":Jkg": "J/kg",
    }

    for om_name in om_names:
        mm_param = om_to_mm.get(om_name)
        if mm_param is None:
            continue
        dates_arr = response_by_param.get(mm_param) or []
        if not dates_arr:
            # Meteomatics may legitimately skip a parameter when the model
            # doesn't carry it — fill with Nones aligned to the time grid
            hourly[om_name] = [None] * len(times_normalized)
        else:
            # Map dates to indices in our master time list. They should be
            # parallel by construction but be defensive.
            values_by_time = {_normalize_time(d["date"]): _clean_reserved(d.get("value"))
                              for d in dates_arr}
            hourly[om_name] = [values_by_time.get(t) for t in times_normalized]

            # Translate weather symbol to WMO
            if om_name == "weather_code":
                hourly[om_name] = [_meteomatics_symbol_to_wmo(v) for v in hourly[om_name]]

        # Unit label — find the suffix after the last ':'
        if ":" in mm_param:
            suffix = ":" + mm_param.split(":")[-1]
            hourly_units[om_name] = UNIT_LABELS.get(suffix, suffix.lstrip(":"))
        else:
            hourly_units[om_name] = ""

    # Elevation: Meteomatics' timeseries endpoint doesn't include station
    # elevation. Rather than returning None (which trips downstream code
    # that does `data.get('elevation', 0) * ...`), we omit the key entirely
    # so callers' `.get('elevation', 0)` defaults work. Open-Meteo's free
    # elevation endpoint is hit separately by the data_ingest dispatcher.
    return {
        "hourly": hourly,
        "hourly_units": hourly_units,
    }


def _extract_run_info(payload: dict) -> dict:
    """Extracts run cycle metadata from a Meteomatics response.

    Meteomatics returns a `dateGenerated` ISO timestamp at the top level.
    That's the time the response was generated, not the model initialization
    time. The model init time isn't exposed in the standard timeseries
    endpoint — we'd need a separate metadata call.

    For now we use `dateGenerated` as a proxy. This is close enough for the
    "Xh ago" display but doesn't precisely tell you the cycle (e.g. 00Z/12Z).
    For most operational use that's acceptable since Meteomatics ingests
    continuously and the response always reflects the freshest data.

    A future enhancement could call the /init_date endpoint per model.
    """
    ts = payload.get("dateGenerated")
    if not ts:
        return {}
    try:
        # Format: "2026-05-29T12:34:56Z"
        if ts.endswith("Z"):
            ts = ts[:-1]
        run_dt = datetime.fromisoformat(ts).replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        age_hours = int((now - run_dt).total_seconds() / 3600)
        return {
            "run_cycle_z": f"{run_dt.hour:02d}Z",
            "run_date": run_dt.strftime("%Y-%m-%d"),
            "run_datetime_utc": run_dt,
            "age_hours": age_hours,
        }
    except (ValueError, TypeError) as e:
        logger.debug("Meteomatics run-info parse failed: %s", e)
        return {}


# =============================================================================
# SELF-TEST (2026-12-01) — read-only, admin-triggered from Diagnostics
# =============================================================================
# ARMS cannot know from documentation which models the VCAG contract includes,
# which parameters each model serves, or how far ahead each model runs. The
# vendor documents meta requests that answer exactly that:
#   get_time_range?source=<id>&parameters=<list>  -> per-parameter min/max date
#   get_init_date?source=<id>&valid_date=<t>&parameters=<p> -> model run time
#   user_stats_json                                -> usage and contract limits
# plus a tiny data query per model. The self-test runs them for every
# candidate model and reports raw HTTP status and Meteomatics' own message, so
# routing decisions are made from the account's real answers, not guesses.
#
# It never touches the circuit breaker or any cache, and it is only ever run
# from the Diagnostics button.

# (source id, label). Vendor IDs from "Models and Data Sources". The last two
# are the IDs ARMS has been sending; included to confirm they are not valid.
MM_SELFTEST_SOURCES = [
    ("mix", "Meteomatics MIX"),
    ("mm-us1k", "US1k (Meteomatics 1 km)"),
    ("mm-euro1k", "EURO1k (Meteomatics 1 km)"),
    ("ncep-hrrr", "HRRR"),
    ("ncep-gfs", "GFS"),
    ("ecmwf-ifs", "ECMWF IFS"),
    ("ecmwf-aifs", "ECMWF AIFS"),
    ("cmc-gem", "GEM Global"),
    ("dwd-icon-global", "ICON Global"),
    ("dwd-icon-eu", "ICON-EU"),
    ("dwd-icon-d2", "ICON-D2"),
    ("mf-arome", "AROME"),
    ("ukmo-um10", "UKMO UM 10 km"),
    ("ai-graphcast-ecmwf-ifs", "GraphCast"),
    ("ai-fourcast-ecmwf-ifs", "FourCastNet"),
    ("dwd-icon", "legacy ID in ARMS"),
    ("ukmo-euro4", "legacy ID in ARMS"),
]

# Ten parameters (one query's cap): the core, plus the products ARMS needs
# that raw models may not carry.
MM_SELFTEST_PARAMS = [
    "t_2m:C", "wind_speed_10m:kn", "wind_gusts_10m_1h:kn", "wind_speed_120m:kn",
    "weather_code_1h:idx", "weather_symbol_1h:idx", "visibility:m",
    "precip_1h:mm", "sfc_pressure:hPa", "gh_850hPa:m",
]


def _selftest_get(path: str, creds: tuple, timeout: float = 30.0) -> dict:
    """One authenticated GET, no retry, no breaker, no cache.
    Returns {"status", "ms", "body"} with the body truncated for display."""
    import base64
    import urllib.request
    import urllib.error
    url = f"{METEOMATICS_BASE}/{path}"
    auth = base64.b64encode(f"{creds[0]}:{creds[1]}".encode()).decode()
    req = urllib.request.Request(url, headers={
        "Authorization": f"Basic {auth}", "User-Agent": "VectorCheck-ARMS-selftest/1.0"})
    t0 = _time.time()
    try:
        with _MM_GATE:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", errors="replace")
                return {"status": r.status, "ms": int((_time.time() - t0) * 1000), "body": body}
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return {"status": e.code, "ms": int((_time.time() - t0) * 1000), "body": body}
    except Exception as e:
        return {"status": None, "ms": int((_time.time() - t0) * 1000), "body": f"network: {e}"}


def _selftest_series(body: str) -> list:
    """Values from a single-parameter JSON timeseries body, or []."""
    import json as _json
    try:
        data = _json.loads(body).get("data") or []
        return [(d.get("date"), d.get("value")) for d in data[0]["coordinates"][0]["dates"]]
    except Exception:
        return []


def _selftest_csv_rows(body: str) -> list:
    """Rows of a semicolon CSV meta reply, header dropped."""
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    return [ln.split(";") for ln in lines[1:]]


def selftest_one_source(source: str, lat: float, lon: float, creds: tuple) -> dict:
    """Runs every check for one model. Never raises."""
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    t_now = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    t_end = (now + timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ")
    loc = f"{lat:.4f},{lon:.4f}"
    out = {"source": source}
    try:
        # 1-2. Licence + spatial coverage, with source= and with model=.
        for key, sel in (("data_source", "source"), ("data_model", "model")):
            r = _selftest_get(f"{t_now}/t_2m:C/{loc}/json?{sel}={source}", creds)
            vals = _selftest_series(r["body"]) if r["status"] == 200 else []
            out[key] = {"status": r["status"], "ms": r["ms"],
                        "value": vals[0][1] if vals else None,
                        "msg": "" if r["status"] == 200 else r["body"][:200]}
        # A licence/auth refusal answers everything below too: stop here
        # rather than spend a dozen more requests on the same answer.
        if out["data_source"]["status"] in (401, 402, 403) and \
                out["data_model"]["status"] in (401, 402, 403):
            out["skipped"] = "not licensed or not authorised on this account"
            return out
        # 3. Horizon: what does 72 h return? 200 / 206 / 404, and how far data goes.
        r = _selftest_get(f"{t_now}--{t_end}:PT1H/t_2m:C/{loc}/json?source={source}", creds)
        vals = _selftest_series(r["body"]) if r["status"] in (200, 206) else []
        good = [d for d, v in vals if isinstance(v, (int, float)) and v not in MM_RESERVED_VALUES]
        out["horizon_72h"] = {"status": r["status"], "steps": len(vals),
                              "valid_steps": len(good),
                              "reserved_steps": len(vals) - len(good),
                              "last_valid": good[-1] if good else None,
                              "msg": "" if r["status"] in (200, 206) else r["body"][:200]}
        # 4. Per-parameter availability via get_time_range (all ten at once,
        #    then one at a time if the combined request is refused).
        params = ",".join(MM_SELFTEST_PARAMS)
        r = _selftest_get(f"get_time_range?source={source}&parameters={params}", creds)
        ranges = {}
        if r["status"] == 200:
            for row in _selftest_csv_rows(r["body"]):
                if len(row) >= 3:
                    ranges[row[0]] = {"status": 200, "min": row[1], "max": row[2]}
            out["time_range_mode"] = "combined"
        else:
            out["time_range_mode"] = f"per-parameter (combined HTTP {r['status']})"
            for p in MM_SELFTEST_PARAMS:
                rp = _selftest_get(f"get_time_range?source={source}&parameters={p}", creds)
                rows = _selftest_csv_rows(rp["body"]) if rp["status"] == 200 else []
                if rows and len(rows[0]) >= 3:
                    ranges[p] = {"status": 200, "min": rows[0][1], "max": rows[0][2]}
                else:
                    ranges[p] = {"status": rp["status"], "msg": rp["body"][:120]}
        out["time_range"] = ranges
        # 5. Real model run behind the data.
        r = _selftest_get(f"get_init_date?source={source}&valid_date={t_now}&parameters=t_2m:C", creds)
        rows = _selftest_csv_rows(r["body"]) if r["status"] == 200 else []
        out["init_date"] = {"status": r["status"],
                            "value": rows[0][1] if rows and len(rows[0]) > 1 else None,
                            "msg": "" if r["status"] == 200 else r["body"][:160]}
    except Exception as e:                                   # never propagate
        out["exception"] = f"{type(e).__name__}: {e}"
    return out


def run_meteomatics_self_test(lat: float, lon: float) -> dict:
    """Full self-test at one location. Read-only; admin button only."""
    from concurrent.futures import ThreadPoolExecutor
    creds = _get_credentials()
    if creds is None:
        return {"error": "no Meteomatics credentials configured"}
    t0 = _time.time()
    report = {"generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
              "location": [round(lat, 4), round(lon, 4)]}
    us = _selftest_get("user_stats_json", creds)
    try:
        import json as _json
        report["user_stats"] = _json.loads(us["body"]) if us["status"] == 200 else {
            "status": us["status"], "msg": us["body"][:200]}
    except Exception:
        report["user_stats"] = {"status": us["status"], "msg": us["body"][:200]}
    with ThreadPoolExecutor(max_workers=3) as ex:
        report["sources"] = list(ex.map(
            lambda s: selftest_one_source(s[0], lat, lon, creds), MM_SELFTEST_SOURCES))
    labels = dict(MM_SELFTEST_SOURCES)
    for row in report["sources"]:
        row["label"] = labels.get(row["source"], "")
    report["elapsed_s"] = round(_time.time() - t0, 1)
    return report
