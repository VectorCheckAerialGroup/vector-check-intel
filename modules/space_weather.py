import urllib.request
import json
import re
from datetime import datetime, timezone


# =============================================================================
# NOAA SWPC ENDPOINT CHAIN
# Tried in order. If one fails or returns no parseable Kp data, the next is
# attempted before falling back to the degradation message.
#
# 1. noaa-planetary-k-index-forecast.json  — 3-day forecast, 3-hr intervals
# 2. noaa-planetary-k-index.json           — recent actuals, 3-hr intervals
# 3. planetary_k_index_1m.json             — 1-minute resolution actuals
# =============================================================================
_ENDPOINTS = [
    "https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json",
    "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json",
    "https://services.swpc.noaa.gov/json/planetary_k_index_1m.json",
]

_REQUEST_TIMEOUT_S = 10   # Raised from 5s — NOAA CDN can be slow under load


def _fetch_json(url: str) -> list | None:
    """
    Fetches a URL and returns parsed JSON, or None on any failure.
    Isolation: exceptions do not propagate to the caller.
    """
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'VectorCheck-ARMS/2.1'})
        with urllib.request.urlopen(req, timeout=_REQUEST_TIMEOUT_S) as resp:
            raw = resp.read().decode('utf-8')
        return json.loads(raw)
    except Exception:
        return None


def _extract_kp_from_row(row) -> tuple[str | None, float | None]:
    """
    Extracts (time_str, kp_float) from a single row regardless of whether
    the row is a list or a dict, and regardless of field name variants.

    Returns (None, None) if the row cannot be parsed.
    Per-row isolation: no exception escapes this function.
    """
    try:
        if isinstance(row, dict):
            time_str = row.get("time_tag") or row.get("time") or row.get("TimeStamp")
            # NOAA has used "kp", "kp_index", and "Kp" at various times
            kp_raw = (
                row.get("kp") if row.get("kp") is not None else
                row.get("kp_index") if row.get("kp_index") is not None else
                row.get("Kp")
            )

        elif isinstance(row, list):
            # Skip header rows — any list whose first element is a string
            # that doesn't parse as a datetime is a header
            if not row or not isinstance(row[0], str):
                return None, None
            # Quick sanity check: if the first element looks like a column name, skip it
            if row[0].lower() in ("time_tag", "time", "timestamp"):
                return None, None
            time_str = row[0]
            kp_raw   = row[1] if len(row) >= 2 else None

        else:
            return None, None

        if not time_str or kp_raw is None:
            return None, None

        # Normalise kp_raw → float
        # NOAA has returned both numeric (JSON number) and string "3.67" values
        kp_float = float(kp_raw)

        # Sanity check: Kp is 0–9
        if not (0.0 <= kp_float <= 9.0):
            return None, None

        return time_str, kp_float

    except Exception:
        return None, None


def _parse_time(time_str: str) -> datetime | None:
    """
    Attempts several known NOAA time formats.
    Returns a UTC-aware datetime, or None on failure.
    """
    # Ordered by frequency of occurrence in NOAA feeds
    formats = [
        "%Y-%m-%d %H:%M:%S",   # standard forecast format: "2026-04-05 12:00:00"
        "%Y-%m-%dT%H:%M:%SZ",  # ISO 8601 with Z
        "%Y-%m-%dT%H:%M:%S",   # ISO 8601 without Z
        "%Y-%m-%d %H:%M",      # truncated
    ]
    for fmt in formats:
        try:
            return datetime.strptime(time_str.strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _find_best_kp(data: list, target_dt_utc: datetime) -> float | None:
    """
    Iterates over a NOAA JSON payload and returns the Kp value whose
    timestamp is closest to target_dt_utc.

    Each row is processed in complete isolation — a bad row is silently
    skipped and never causes the entire parse to fail.
    """
    best_kp:  float | None = None
    min_diff: float        = float('inf')

    for row in data:
        time_str, kp_float = _extract_kp_from_row(row)

        if time_str is None or kp_float is None:
            continue

        row_dt = _parse_time(time_str)
        if row_dt is None:
            continue

        diff = abs((row_dt - target_dt_utc).total_seconds())
        if diff < min_diff:
            min_diff = diff
            best_kp  = kp_float

    return best_kp


def _kp_to_risk(kp_val: int) -> tuple[str, str]:
    """Translates integer Kp to (risk_label, operational_impact) for UAS ops."""
    if kp_val <= 3:
        return (
            "LOW (G0)",
            "Optimal GNSS lock. Minimal ionospheric scintillation expected. C2 link stable."
        )
    elif kp_val == 4:
        return (
            "MODERATE (G0)",
            "Slight ionospheric degradation possible. Verify minimum satellite count and HDOP before launch."
        )
    elif kp_val == 5:
        return (
            "HIGH (G1)",
            "Minor GNSS positioning errors likely. Potential for intermittent C2 link degradation and compass anomalies."
        )
    else:  # kp_val >= 6
        return (
            "SEVERE (G2+)",
            "CRITICAL: High probability of GNSS loss of lock, flyaways, and C2 link failure. Manual ATTI mode readiness required."
        )


def get_kp_index(target_dt_utc: datetime) -> dict:
    """
    Fetches the Planetary K-index from NOAA SWPC and evaluates GNSS/C2 risk.

    Endpoint chain:
      1. noaa-planetary-k-index-forecast.json  (3-day forecast)
      2. noaa-planetary-k-index.json           (recent actuals)
      3. planetary_k_index_1m.json             (1-min actuals, last resort)

    Each endpoint and each data row is independently isolated — a failure in
    one row never aborts the parse of the remaining rows, and a failure of one
    endpoint automatically triggers the next in the chain.

    Returns a dict with keys: 'kp', 'risk', 'impact'.
    """
    last_error_context = "No endpoints responded."

    for endpoint_url in _ENDPOINTS:
        data = _fetch_json(endpoint_url)

        if data is None:
            last_error_context = f"Network failure on {endpoint_url.split('/')[-1]}."
            continue

        if not isinstance(data, list) or len(data) == 0:
            last_error_context = f"Unexpected payload structure from {endpoint_url.split('/')[-1]}."
            continue

        best_kp = _find_best_kp(data, target_dt_utc)

        if best_kp is not None:
            kp_int        = int(round(best_kp))
            risk, impact  = _kp_to_risk(kp_int)
            return {
                'kp':     str(kp_int),
                'risk':   risk,
                'impact': impact,
            }

        # This endpoint returned parseable JSON but zero valid Kp rows
        last_error_context = f"Valid JSON received from {endpoint_url.split('/')[-1]} but no parseable Kp values found."

    # All endpoints exhausted — return graceful degradation
    return {
        'kp':     "---",
        'risk':   "UNAVAILABLE",
        'impact': (
            f"Space weather data temporarily unavailable ({last_error_context}) "
            "Monitor local GNSS satellite count and HDOP closely prior to launch. "
            "Consider delaying operations if GNSS lock is below minimums."
        ),
    }


# =============================================================================
# FULL NOAA SWPC BRIEF (2026-12-01) — advisory only, no Go/No-Go effect
# =============================================================================
# Owner decision 2026-12-01: pull every NOAA SWPC product useful to UAS ops;
# keep it advisory until it has been watched in service. NRCan regional Khr
# and BoM are deferred (no API / no Australian ops).
#
# Every product is fetched independently. One failing feed never hides the
# others, and a failed feed says so: nothing here is ever invented. Each
# result carries the time of the data it reports.
#
# Feeds (all public domain, no key), checked live 2026-12-01:
#   products/noaa-scales.json                     G/S/R now + 3 days
#   json/planetary_k_index_1m.json                estimated Kp, 1-minute
#   products/noaa-planetary-k-index.json          observed Kp, 3-hourly
#   products/noaa-planetary-k-index-forecast.json Kp forecast, 3 days
#   json/geospace/geospace_pred_est_kp_1_hour.json Geospace model Kp, ~1 h ahead
#   json/geospace/geospace_dst_1_hour.json         Geospace model Dst, ~1 h ahead
#   products/kyoto-dst.json                        observed Dst
#   json/rtsw/rtsw_mag_1m.json, rtsw_wind_1m.json  solar wind at L1
#   products/glotec/geojson_2d_urt.json            GloTEC index -> latest TEC map
#   json/ovation_aurora_latest.json                aurora probability grid
#   json/goes/primary/xray-flares-latest.json      X-ray class now
#   json/goes/primary/integral-protons-6-hour.json >=10 MeV protons
#   json/f107_cm_flux.json                         F10.7
#   products/alerts.json                           SWPC alerts/warnings/watches
#   json/icao-space-weather-advisories.json        ICAO advisories

SWPC_BASE = "https://services.swpc.noaa.gov"


def _swpc(path: str, timeout: float = 12.0):
    """GET one SWPC JSON product. Returns (data, error_text)."""
    try:
        from modules.http_client import fetch_json
        return fetch_json(f"{SWPC_BASE}/{path}", timeout=timeout, retries=1), None
    except Exception as e:                                # never propagate
        return None, f"{type(e).__name__}: {str(e)[:120]}"


def _t(s):
    """Parse SWPC time strings ('2026-12-01T05:02:00', '...Z', '2026-12-01 05:02:00')."""
    if not s:
        return None
    try:
        s = str(s).replace(" ", "T").rstrip("Z")
        return datetime.fromisoformat(s[:19]).replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _f(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _scales():
    d, err = _swpc("products/noaa-scales.json")
    if err or not isinstance(d, dict):
        return {"ok": False, "error": err or "unexpected payload"}
    days = []
    for k in sorted(d, key=lambda x: int(x) if str(x).isdigit() else 99):
        if not str(k).isdigit() or int(k) > 3:
            continue
        r = d[k]
        days.append({
            "slot": "now" if k == "0" else f"day {k}",
            "date": r.get("DateStamp"),
            "G": (r.get("G") or {}).get("Scale"),
            "S": (r.get("S") or {}).get("Scale"),
            "R": (r.get("R") or {}).get("Scale"),
            "S_prob": (r.get("S") or {}).get("Prob"),
            "R_minor_prob": (r.get("R") or {}).get("MinorProb"),
            "R_major_prob": (r.get("R") or {}).get("MajorProb"),
        })
    return {"ok": bool(days), "days": days, "error": None if days else "no scale rows"}


def _kp_block():
    out = {"ok": False}
    d1, e1 = _swpc("json/planetary_k_index_1m.json")
    rows = [r for r in (d1 or []) if isinstance(r, dict) and _f(r.get("estimated_kp")) is not None]
    if rows:
        last = max(rows, key=lambda r: r.get("time_tag", ""))
        out.update(ok=True, kp_1m=_f(last["estimated_kp"]), kp_1m_time=last["time_tag"])
    d2, e2 = _swpc("products/noaa-planetary-k-index.json")
    rows = [r for r in (d2 or []) if isinstance(r, dict) and _f(r.get("Kp")) is not None]
    if rows:
        last = max(rows, key=lambda r: r.get("time_tag", ""))
        out.update(ok=True, kp_3h=_f(last["Kp"]), kp_3h_time=last["time_tag"])
    d3, e3 = _swpc("products/noaa-planetary-k-index-forecast.json")
    now = datetime.now(timezone.utc)
    fc = [(t, _f(r.get("kp"))) for r in (d3 or []) if isinstance(r, dict)
          for t in [_t(r.get("time_tag"))] if t and r.get("observed") == "predicted"]
    fc = [(t, v) for t, v in fc if v is not None]
    if fc:
        from datetime import timedelta

        def mx(h):
            # 3-hour blocks that overlap [now, now + h]
            vals = [v for t, v in fc if t + timedelta(hours=3) > now and t < now + timedelta(hours=h)]
            return max(vals) if vals else None
        out.update(ok=True, kp_fc_max_24h=mx(24), kp_fc_max_72h=mx(72))
    d4, e4 = _swpc("json/geospace/geospace_pred_est_kp_1_hour.json")
    rows = [r for r in (d4 or []) if isinstance(r, dict) and _f(r.get("k")) is not None]
    if rows:
        last = max(rows, key=lambda r: r.get("model_prediction_time", ""))
        out.update(ok=True, kp_geospace=_f(last["k"]), kp_geospace_time=last["model_prediction_time"])
    errs = [e for e in (e1, e2, e3, e4) if e]
    if errs:
        out["error"] = "; ".join(errs)
    return out


def _dst_block():
    out = {"ok": False}
    d1, e1 = _swpc("products/kyoto-dst.json")
    rows = [r for r in (d1 or []) if isinstance(r, dict) and _f(r.get("dst")) is not None]
    if rows:
        last = max(rows, key=lambda r: r.get("time_tag", ""))
        out.update(ok=True, dst=_f(last["dst"]), dst_time=last["time_tag"])
    d2, e2 = _swpc("json/geospace/geospace_dst_1_hour.json")
    rows = [r for r in (d2 or []) if isinstance(r, dict) and _f(r.get("dst")) is not None]
    if rows:
        last = max(rows, key=lambda r: r.get("time_tag", ""))
        out.update(ok=True, dst_geospace=_f(last["dst"]), dst_geospace_time=last["time_tag"])
    errs = [e for e in (e1, e2) if e]
    if errs:
        out["error"] = "; ".join(errs)
    return out


def _solar_wind():
    """Latest active L1 solar wind, plus mean Bz over the last 30 active minutes.
    Sustained southward Bz with fast wind is what drives storms 30-60 min later."""
    from datetime import timedelta
    mag, e1 = _swpc("json/rtsw/rtsw_mag_1m.json")
    wind, e2 = _swpc("json/rtsw/rtsw_wind_1m.json")
    out = {"ok": False}
    m = [r for r in (mag or []) if isinstance(r, dict) and r.get("active") and _f(r.get("bz_gsm")) is not None]
    if m:
        m.sort(key=lambda r: r.get("time_tag", ""))
        last = m[-1]
        t_last = _t(last["time_tag"])
        recent = [_f(r["bz_gsm"]) for r in m if t_last and _t(r["time_tag"]) and
                  _t(r["time_tag"]) >= t_last - timedelta(minutes=30)]
        out.update(ok=True, bz=_f(last["bz_gsm"]), bt=_f(last.get("bt")),
                   bz_30min_mean=round(sum(recent) / len(recent), 2) if recent else None,
                   mag_time=last["time_tag"], mag_source=last.get("source"))
    w = [r for r in (wind or []) if isinstance(r, dict) and r.get("active") and _f(r.get("proton_speed")) is not None]
    if w:
        last = max(w, key=lambda r: r.get("time_tag", ""))
        out.update(ok=True, speed=_f(last["proton_speed"]), density=_f(last.get("proton_density")),
                   wind_time=last["time_tag"], wind_source=last.get("source"))
    errs = [e for e in (e1, e2) if e]
    if errs:
        out["error"] = "; ".join(errs)
    return out


def _nearest(points, lat, lon):
    """Nearest (lon, lat, ...) grid point with longitude wrap."""
    def d2(p):
        dlon = abs(((p[0] - lon) + 180.0) % 360.0 - 180.0)
        return (p[1] - lat) ** 2 + dlon ** 2
    return min(points, key=d2) if points else None


def _glotec(lat, lon):
    """Total electron content at the nearest GloTEC grid point. TEC in TECU;
    anomaly is the difference from SWPC's recent background. Advisory: ARMS
    has no calibrated GNSS-error threshold for it yet."""
    idx, err = _swpc("products/glotec/geojson_2d_urt.json")
    if err or not isinstance(idx, list) or not idx:
        return {"ok": False, "error": "GloTEC index: " + ((err or "empty").split(" (url:")[0])}
    files = sorted((r for r in idx if isinstance(r, dict) and r.get("url")),
                   key=lambda r: r.get("time_tag", ""), reverse=True)
    if not files:
        return {"ok": False, "error": "no GloTEC file listed"}
    # The index can list a map before the file is readable (403/404 for a few
    # minutes). Walk back through the newest few; maps are 10 minutes apart.
    g, latest, errs = None, None, []
    for cand in files[:4]:
        g, err = _swpc(cand["url"].lstrip("/"), timeout=20)
        if not err and isinstance(g, dict):
            latest = cand
            break
        e = (err or "bad file").split(" (url:")[0]
        m = re.search(r"HTTP (\d{3})", e)
        errs.append(f"HTTP {m.group(1)}" if m else e.replace("HttpFetchError: ", ""))
        g = None
    if g is None:
        # Short enough to read on the tile; full list stays in the payload.
        uniq = sorted(set(errs))
        return {"ok": False,
                "error": f"index OK, newest {len(errs)} maps refused ({', '.join(uniq)})",
                "map_errors": errs}
    pts = []
    for f in g.get("features") or []:
        try:
            x, y = f["geometry"]["coordinates"][:2]
            p = f["properties"]
            pts.append((float(x), float(y), _f(p.get("tec")), _f(p.get("anomaly")), p.get("quality_flag")))
        except (KeyError, TypeError, ValueError):
            continue
    n = _nearest(pts, lat, lon)
    if not n or n[2] is None:
        return {"ok": False, "error": "no TEC at a grid point near the site"}
    return {"ok": True, "tec": round(n[2], 1), "anomaly": None if n[3] is None else round(n[3], 1),
            "quality_flag": n[4], "grid_point": [n[1], n[0]], "time": latest.get("time_tag"),
            "fallback_steps": len(errs)}


def _aurora(lat, lon):
    d, err = _swpc("json/ovation_aurora_latest.json", timeout=20)
    if err or not isinstance(d, dict):
        return {"ok": False, "error": err or "unexpected payload"}
    pts = [(float(c[0]), float(c[1]), c[2]) for c in d.get("coordinates") or []
           if isinstance(c, (list, tuple)) and len(c) >= 3]
    n = _nearest([(p[0] if p[0] <= 180 else p[0] - 360, p[1], p[2]) for p in pts], lat, lon)
    if not n:
        return {"ok": False, "error": "empty aurora grid"}
    return {"ok": True, "probability_pct": n[2], "forecast_time": d.get("Forecast Time"),
            "observation_time": d.get("Observation Time")}


def _radiation_radio():
    out = {"ok": False}
    x, e1 = _swpc("json/goes/primary/xray-flares-latest.json")
    if isinstance(x, list) and x and isinstance(x[0], dict):
        r = x[0]
        out.update(ok=True, xray_class=r.get("current_class"), xray_time=r.get("time_tag"),
                   last_flare_max_class=r.get("max_class"), last_flare_max_time=r.get("max_time"))
    p, e2 = _swpc("json/goes/primary/integral-protons-6-hour.json")
    rows = [r for r in (p or []) if isinstance(r, dict) and r.get("energy") == ">=10 MeV"
            and _f(r.get("flux")) is not None]
    if rows:
        last = max(rows, key=lambda r: r.get("time_tag", ""))
        out.update(ok=True, protons_10mev_pfu=round(_f(last["flux"]), 2), protons_time=last["time_tag"])
    f, e3 = _swpc("json/f107_cm_flux.json")
    rows = [r for r in (f or []) if isinstance(r, dict) and _f(r.get("flux")) is not None]
    if rows:
        last = max(rows, key=lambda r: r.get("time_tag", ""))
        out.update(ok=True, f107=_f(last["flux"]), f107_time=last["time_tag"])
    errs = [e for e in (e1, e2, e3) if e]
    if errs:
        out["error"] = "; ".join(errs)
    return out


def _alerts(hours: int = 24):
    from datetime import timedelta
    d, err = _swpc("products/alerts.json")
    if err or not isinstance(d, list):
        return {"ok": False, "error": err or "unexpected payload"}
    now = datetime.now(timezone.utc)
    latest_by_code = {}
    for r in d:
        if not isinstance(r, dict):
            continue
        t = _t(r.get("issue_datetime"))
        if not t or t < now - timedelta(hours=hours):
            continue
        msg = r.get("message") or ""
        code = next((ln.split(":", 1)[1].strip() for ln in msg.splitlines()
                     if ln.startswith("Space Weather Message Code")), r.get("product_id") or "?")
        head = next((ln.strip() for ln in msg.splitlines()
                     if ln.strip().split(":", 1)[0].upper().endswith(("ALERT", "WARNING", "WATCH", "SUMMARY", "CANCEL"))
                     or ln.strip().startswith(("ALERT:", "WARNING:", "WATCH:", "EXTENDED WARNING", "CONTINUED ALERT", "SUMMARY:"))), "")
        if code not in latest_by_code or t > latest_by_code[code]["time"]:
            latest_by_code[code] = {"code": code, "time": t, "headline": head[:160]}
    items = sorted(latest_by_code.values(), key=lambda a: a["time"], reverse=True)
    for a in items:
        a["time"] = a["time"].strftime("%Y-%m-%d %H:%MZ")
    return {"ok": True, "items": items, "window_h": hours}


def _icao():
    d, err = _swpc("json/icao-space-weather-advisories.json")
    if err or not isinstance(d, list):
        return {"ok": False, "error": err or "unexpected payload"}
    return {"ok": True, "count": len(d), "items": d[:5]}


def get_space_weather_brief(lat: float, lon: float) -> dict:
    """Every NOAA SWPC product ARMS uses, fetched in parallel. Advisory only.
    Never raises; each section reports ok / error on its own."""
    from concurrent.futures import ThreadPoolExecutor
    jobs = {
        "scales": _scales, "kp": _kp_block, "dst": _dst_block,
        "solar_wind": _solar_wind, "tec": lambda: _glotec(lat, lon),
        "aurora": lambda: _aurora(lat, lon), "radiation_radio": _radiation_radio,
        "alerts": _alerts, "icao": _icao,
    }
    out = {"generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {k: ex.submit(fn) for k, fn in jobs.items()}
        for k, fut in futs.items():
            try:
                out[k] = fut.result()
            except Exception as e:                        # belt and braces
                out[k] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return out
