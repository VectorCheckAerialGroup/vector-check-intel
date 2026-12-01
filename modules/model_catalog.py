"""
VECTOR CHECK AERIAL GROUP INC. — Model catalogue and provider gate

ONE list of every NWP model ARMS can use, and ONE rule for where each comes
from. The forecast selector, Model Analysis, the Model Performance scorecard
and the UAS sounding verification all read this module (2026-12-01).

PROVIDER RULE (owner decision, 2026-11-30)
  1. Meteomatics first, for every model the VCAG licence grants AT THIS SITE.
  2. Open-Meteo (paid customer API) for everything else, and as the fallback
     when Meteomatics fails for a model it normally serves.
  Both are decided by a live probe, never assumed. The 2026-12-01 self-test
  showed the account grants MIX only: every raw model answered 403 "not
  granted with this subscription type (e.g. trial)". When the licence grows,
  the probe sees 200 and the model moves to Meteomatics with no code change.

PROBES
  Meteomatics: one parameter, one time step at the site. 200 with a real
               value = ok. 400/401/402/403/404 = unavailable (licence, unknown
               ID, or outside the domain). 429/5xx/network = unknown.
  Open-Meteo:  temperature and wind for 2 days at the site with models=<id>.
               200 with at least 12 non-null hours = ok. 400 (bad ID) or all
               null (outside the domain) = unavailable. 429/5xx/network =
               unknown.
  Cache: ok 24 h, unavailable 6 h, unknown never cached (asked again next
  time). Probes are cheap and run in parallel.

MODEL IDs
  Meteomatics: vendor "Models and Data Sources" page (checked 2026-12-01).
  Open-Meteo:  MultiDomains enum in open-meteo/open-meteo
               (Sources/App/Controllers/ForecastapiController.swift).
  "Seamless" and "best match" endpoints are deliberately NOT used: they splice
  several models under one name (Open-Meteo "GFS" was HRRR for 46 hours).

WHAT EACH PANEL SHOWS (owner decision, 2026-11-30)
  Scorecard and soundings: every available model.
  Selector and Model Analysis: the best FEATURED_COUNT performers by the
  scorecard once it has scored them, MIX always included; until then the
  default order below.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("arms.model_catalog")

FEATURED_COUNT = 7

WORLD = (-90.0, 90.0, -180.0, 180.0)            # (lat_min, lat_max, lon_min, lon_max)
NORTH_AMERICA = (10.0, 75.0, -170.0, -50.0)
CONUS_PLUS = (20.0, 56.0, -135.0, -55.0)          # NCEP 3 km domains reach southern Canada
CANADA_HRDPS = (35.0, 80.0, -152.0, -40.0)
HRDPS_WEST = (44.0, 62.0, -140.0, -110.0)
EUROPE = (25.0, 75.0, -30.0, 50.0)
CENTRAL_EUROPE = (42.0, 58.0, -2.0, 22.0)
FRANCE = (37.0, 56.0, -12.0, 17.0)
UK = (48.0, 62.0, -12.0, 4.0)
BENELUX = (49.0, 56.0, 0.0, 10.0)
NORDIC = (52.0, 75.0, -2.0, 35.0)
ALPS = (43.0, 49.5, 3.0, 17.5)
ITALY = (35.0, 48.0, 5.0, 20.0)
JAPAN = (20.0, 50.0, 118.0, 152.0)


@dataclass(frozen=True)
class ModelSpec:
    key: str                     # short name: Model Analysis, scorecard, soundings
    label: str                   # forecast-selector label
    mm_id: Optional[str]         # Meteomatics source ID, or None
    om_id: Optional[str]         # Open-Meteo models= ID, or None
    om_meta: Optional[str]       # Open-Meteo /data/<domain>/static/meta.json domain
    res_km: float                # native grid spacing; orders the matrix
    rank: int                    # default featured order (lower = earlier)
    bounds: tuple = WORLD        # generous box; the probe decides inside it


CATALOG = (
    # ---- Blends and Meteomatics' own models ---------------------------------
    ModelSpec("MIX", "Meteomatics MIX", "mix", None, None, 4.0, 1),
    ModelSpec("US1K", "US1k (Meteomatics 1km)", "mm-us1k", None, None, 1.0, 3, CONUS_PLUS),
    ModelSpec("EURO1K", "EURO1k (Meteomatics 1km)", "mm-euro1k", None, None, 1.0, 3, EUROPE),
    ModelSpec("NBM", "NBM (NOAA blend 2.5km)", None, "ncep_nbm_conus", "ncep_nbm_conus", 2.5, 40, CONUS_PLUS),
    # ---- North American regional ----------------------------------------------
    ModelSpec("HRDPS", "HRDPS (Canada 2.5km)", None, "gem_hrdps_continental", "cmc_gem_hrdps", 2.5, 2, CANADA_HRDPS),
    ModelSpec("HRDPS-W", "HRDPS West (1km)", None, "gem_hrdps_west", "cmc_gem_hrdps_west", 1.0, 2, HRDPS_WEST),
    ModelSpec("HRRR", "HRRR (CONUS 3km)", "ncep-hrrr", "ncep_hrrr_conus", "ncep_hrrr_conus", 3.0, 4, CONUS_PLUS),
    ModelSpec("RRFS", "RRFS (CONUS 3km)", None, "ncep_rrfs_conus", "ncep_rrfs_conus", 3.0, 8, CONUS_PLUS),
    ModelSpec("RRFS-NA", "RRFS (N. America 13km)", None, "ncep_rrfs_north_america", "ncep_rrfs_north_america", 13.0, 30, NORTH_AMERICA),
    ModelSpec("RDPS", "GEM Regional (10km)", None, "gem_regional", "cmc_gem_rdps", 10.0, 20, NORTH_AMERICA),
    # ---- European regional ----------------------------------------------------
    ModelSpec("ICON-D2", "ICON-D2 (Central Europe 2km)", "dwd-icon-d2", "icon_d2", "dwd_icon_d2", 2.0, 6, CENTRAL_EUROPE),
    ModelSpec("ICON-EU", "ICON-EU (Europe 7km)", "dwd-icon-eu", "icon_eu", "dwd_icon_eu", 7.0, 9, EUROPE),
    ModelSpec("AROME", "AROME (France 2.5km)", "mf-arome", "meteofrance_arome_france", "meteofrance_arome_france0025", 2.5, 6, FRANCE),
    ModelSpec("AROME-HD", "AROME HD (France 1.5km)", None, "meteofrance_arome_france_hd", "meteofrance_arome_france_hd", 1.5, 7, FRANCE),
    ModelSpec("ARPEGE-EU", "ARPEGE Europe (11km)", None, "meteofrance_arpege_europe", "meteofrance_arpege_europe", 11.0, 25, EUROPE),
    ModelSpec("UKV", "UKMO UK (2km)", None, "ukmo_uk_deterministic_2km", "ukmo_uk_deterministic_2km", 2.0, 6, UK),
    ModelSpec("KNMI-EU", "KNMI Harmonie Europe (5.5km)", None, "knmi_harmonie_arome_europe", "knmi_harmonie_arome_europe", 5.5, 12, EUROPE),
    ModelSpec("KNMI-NL", "KNMI Harmonie NL (2km)", None, "knmi_harmonie_arome_netherlands", "knmi_harmonie_arome_netherlands", 2.0, 7, BENELUX),
    ModelSpec("DMI", "DMI Harmonie (2km)", None, "dmi_harmonie_arome_europe", "dmi_harmonie_arome_europe", 2.0, 7, NORDIC),
    ModelSpec("METNO", "MET Norway Nordic (1km)", None, "metno_nordic", "metno_nordic_pp", 1.0, 6, NORDIC),
    ModelSpec("ICON-CH1", "MeteoSwiss ICON-CH1 (1km)", None, "meteoswiss_icon_ch1", "meteoswiss_icon_ch1", 1.0, 6, ALPS),
    ModelSpec("ICON-CH2", "MeteoSwiss ICON-CH2 (2km)", None, "meteoswiss_icon_ch2", "meteoswiss_icon_ch2", 2.0, 8, ALPS),
    ModelSpec("ICON-2I", "ItaliaMeteo ICON-2I (2km)", None, "italia_meteo_arpae_icon_2i", "italia_meteo_arpae_icon_2i", 2.0, 7, ITALY),
    ModelSpec("JMA-MSM", "JMA MSM (Japan 5km)", None, "jma_msm", "jma_msm", 5.0, 6, JAPAN),
    # ---- Global ---------------------------------------------------------------
    ModelSpec("ECMWF", "ECMWF IFS (Global 9km)", "ecmwf-ifs", "ecmwf_ifs", "ecmwf_ifs", 9.0, 5),
    ModelSpec("GFS", "GFS (Global 13km)", "ncep-gfs", "gfs_global", "ncep_gfs013", 13.0, 10),
    ModelSpec("ICON", "ICON (Global 13km)", "dwd-icon-global", "icon_global", "dwd_icon", 13.0, 11),
    ModelSpec("GEM", "GEM Global (15km)", "cmc-gem", "gem_global", "cmc_gem_gdps", 15.0, 14),
    ModelSpec("UKMO", "UKMO Global (10km)", "ukmo-um10", "ukmo_global_deterministic_10km", "ukmo_global_deterministic_10km", 10.0, 12),
    ModelSpec("ARPEGE", "ARPEGE World (25km)", None, "meteofrance_arpege_world", "meteofrance_arpege_world025", 25.0, 26),
    ModelSpec("CMA", "CMA GRAPES (Global)", None, "cma_grapes_global", "cma_grapes_global", 15.0, 28),
    ModelSpec("JMA", "JMA GSM (Global)", None, "jma_gsm", "jma_gsm", 55.0, 29),
    # ---- AI models ------------------------------------------------------------
    ModelSpec("AIFS", "ECMWF AIFS (AI model)", "ecmwf-aifs", "ecmwf_aifs025_single", "ecmwf_aifs025_single", 28.0, 13),
    ModelSpec("AIGFS", "NOAA AIGFS (AI model)", None, "ncep_aigfs025", "ncep_aigfs025", 28.0, 22),
    ModelSpec("AICON", "DWD AICON (AI model)", None, "dwd_aicon_global_native", "dwd_aicon_global_native", 13.0, 23),
    ModelSpec("GRAPHCAST", "GraphCast (AI, from IFS)", "ai-graphcast-ecmwf-ifs", None, None, 28.0, 24),
    ModelSpec("GRAPHCAST-GFS", "GraphCast (AI, from GFS)", None, "gfs_graphcast025", "ncep_gfs_graphcast025", 28.0, 24),
    ModelSpec("FOURCAST", "FourCastNet (AI, from IFS)", "ai-fourcast-ecmwf-ifs", None, None, 28.0, 27),
)

BY_KEY = {m.key: m for m in CATALOG}
BY_LABEL = {m.label: m for m in CATALOG}

# Retired models, kept so a stale reference is caught by audit.py.
RETIRED = {
    "NAM": "NCEP retired NAM on 2026-11-03 (successor RRFS).",
    "ACCESS-G": "BOM ACCESS-G stopped updating 2025-06-26 (Open-Meteo).",
    "KMA": "KMA models discontinued on Open-Meteo 2026-03-31.",
}


def in_bounds(spec: ModelSpec, lat: float, lon: float) -> bool:
    b = spec.bounds
    return (b[0] <= lat <= b[1]) and (b[2] <= lon <= b[3])


# =============================================================================
# PROBES
# =============================================================================
PROBE_TTL_OK_S = 24 * 3600
PROBE_TTL_UNAVAILABLE_S = 6 * 3600
PROBE_MIN_VALID_HOURS = 12

_PROBE_CACHE: dict = {}          # (provider, id, lat2, lon2) -> (state, detail, expires)
_PROBE_LOCK = threading.Lock()


def _cache_get(key):
    with _PROBE_LOCK:
        hit = _PROBE_CACHE.get(key)
    if hit and hit[2] > time.time():
        return hit[0], hit[1]
    return None


def _cache_put(key, state: str, detail: str):
    ttl = {"ok": PROBE_TTL_OK_S, "unavailable": PROBE_TTL_UNAVAILABLE_S}.get(state)
    if ttl is None:
        return                                   # unknown is never cached
    with _PROBE_LOCK:
        _PROBE_CACHE[key] = (state, detail, time.time() + ttl)


def clear_probe_cache() -> None:
    with _PROBE_LOCK:
        _PROBE_CACHE.clear()


def probe_meteomatics(mm_id: str, lat: float, lon: float, creds: tuple) -> tuple:
    """(state, detail). One parameter, one time step. Never raises."""
    key = ("mm", mm_id, round(lat, 2), round(lon, 2))
    hit = _cache_get(key)
    if hit:
        return hit
    from modules.meteomatics_provider import (
        _selftest_get, _selftest_series, MM_RESERVED_VALUES)
    t = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    r = _selftest_get(f"{t.strftime('%Y-%m-%dT%H:%M:%SZ')}/t_2m:C/{lat:.4f},{lon:.4f}"
                      f"/json?source={mm_id}", creds, timeout=15)
    st_code = r["status"]
    if st_code == 200:
        vals = _selftest_series(r["body"])
        v = vals[0][1] if vals else None
        if isinstance(v, (int, float)) and v not in MM_RESERVED_VALUES:
            state, detail = "ok", f"HTTP 200, {r['ms']} ms"
        else:
            state, detail = "unavailable", "HTTP 200 but no data at this site"
    elif st_code in (400, 401, 402, 403, 404):
        state, detail = "unavailable", f"HTTP {st_code}: {r['body'][:120]}"
    else:
        state, detail = "unknown", f"HTTP {st_code}: {r['body'][:120]}"
    _cache_put(key, state, detail)
    return state, detail


def om_model_url(om_id: str, base_forecast_url: str) -> str:
    """Open-Meteo forecast URL pinned to one model. base_forecast_url is
    open_meteo_endpoints.build_url("forecast") resolved on the main thread
    (it reads the API key from Streamlit secrets)."""
    sep = "&" if "?" in base_forecast_url else "?"
    return f"{base_forecast_url}{sep}models={om_id}"


def probe_open_meteo(om_id: str, lat: float, lon: float, model_url: str) -> tuple:
    """(state, detail). Two days of temperature and wind. Never raises."""
    key = ("om", om_id, round(lat, 2), round(lon, 2))
    hit = _cache_get(key)
    if hit:
        return hit
    from modules.http_client import fetch_json, HttpFetchError
    url = (f"{model_url}&latitude={lat:.4f}&longitude={lon:.4f}"
           f"&hourly=temperature_2m,wind_speed_10m&forecast_days=2&timezone=UTC")
    try:
        data = fetch_json(url, timeout=12, retries=1)
        temps = (data.get("hourly") or {}).get("temperature_2m") or []
        n = sum(v is not None for v in temps)
        if n >= PROBE_MIN_VALID_HOURS:
            state, detail = "ok", f"{n} valid hours"
        else:
            state, detail = "unavailable", f"{n} valid hours (outside the domain or no data)"
    except HttpFetchError as e:
        code = getattr(e, "status", None)
        if code in (400, 404):
            state, detail = "unavailable", f"HTTP {code}: {e.message}"
        else:
            state, detail = "unknown", f"HTTP {code}: {e.message}"
    except Exception as e:                       # never propagate
        state, detail = "unknown", f"{type(e).__name__}: {e}"
    _cache_put(key, state, detail)
    return state, detail


# =============================================================================
# RESOLUTION
# =============================================================================
def resolve_all(lat: float, lon: float, mm_creds: Optional[tuple],
                om_forecast_base: str, max_workers: int = 8) -> list:
    """Resolve every catalogue model at one site.

    Returns a list of dicts in catalogue order:
      {"key", "label", "available", "primary", "fallback", "provider",
       "om_url", "om_meta", "res_km", "rank", "mm_state", "om_state",
       "reason"}
    primary / fallback are ("meteomatics", mm_id) or ("open-meteo", url).
    Must be called with credentials and the Open-Meteo base URL read on the
    main thread; probes run in worker threads and never touch Streamlit.
    """
    from concurrent.futures import ThreadPoolExecutor

    jobs = []
    for spec in CATALOG:
        if not in_bounds(spec, lat, lon):
            continue
        if spec.mm_id and mm_creds:
            jobs.append(("mm", spec))
        if spec.om_id:
            jobs.append(("om", spec))

    def run(job):
        kind, spec = job
        if kind == "mm":
            return (kind, spec.key), probe_meteomatics(spec.mm_id, lat, lon, mm_creds)
        url = om_model_url(spec.om_id, om_forecast_base)
        return (kind, spec.key), probe_open_meteo(spec.om_id, lat, lon, url)

    states = {}
    if jobs:
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            for k, v in ex.map(run, jobs):
                states[k] = v

    out = []
    for spec in CATALOG:
        row = {"key": spec.key, "label": spec.label, "res_km": spec.res_km,
               "rank": spec.rank, "om_meta": spec.om_meta,
               "om_url": om_model_url(spec.om_id, om_forecast_base) if spec.om_id else None,
               "available": False, "primary": None, "fallback": None,
               "provider": None, "mm_state": None, "om_state": None, "reason": ""}
        if not in_bounds(spec, lat, lon):
            row["reason"] = "outside the model's domain"
            out.append(row)
            continue
        mm = states.get(("mm", spec.key))
        om = states.get(("om", spec.key))
        row["mm_state"] = mm[0] if mm else ("no credentials" if spec.mm_id else None)
        row["om_state"] = om[0] if om else None
        mm_ok = bool(mm and mm[0] == "ok")
        om_ok = bool(om and om[0] == "ok")
        # An unknown Open-Meteo probe still allows the model as a fallback:
        # the real fetch decides, and fails honestly if it fails.
        om_usable = om_ok or bool(om and om[0] == "unknown")
        if mm_ok:
            row.update(available=True, primary=("meteomatics", spec.mm_id),
                       provider="meteomatics",
                       fallback=("open-meteo", row["om_url"]) if spec.om_id and om_usable else None)
        elif om_ok:
            row.update(available=True, primary=("open-meteo", row["om_url"]),
                       provider="open-meteo")
            if spec.mm_id and mm and mm[0] == "unavailable":
                row["reason"] = "Meteomatics: not granted here; Open-Meteo used"
        else:
            parts = []
            if mm:
                parts.append(f"Meteomatics {mm[0]} ({mm[1]})")
            if om:
                parts.append(f"Open-Meteo {om[0]} ({om[1]})")
            row["reason"] = "; ".join(parts) or "no provider configured"
        out.append(row)
    return out


def featured(resolved: list, ranking: Optional[list] = None,
             n: int = FEATURED_COUNT) -> list:
    """The models shown in the selector and Model Analysis.

    ranking: model keys best-first from the scorecard (only models with enough
    scored samples). MIX is always included when available. Remaining slots
    are filled from the ranking, then by default rank.
    """
    avail = [r for r in resolved if r["available"]]
    by_key = {r["key"]: r for r in avail}
    chosen = []
    if "MIX" in by_key:
        chosen.append("MIX")
    for k in (ranking or []):
        if k in by_key and k not in chosen and len(chosen) < n:
            chosen.append(k)
    for r in sorted(avail, key=lambda r: (r["rank"], r["res_km"])):
        if len(chosen) >= n:
            break
        if r["key"] not in chosen:
            chosen.append(r["key"])
    return [by_key[k] for k in chosen]
