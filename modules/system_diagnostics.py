"""
VECTOR CHECK AERIAL GROUP INC. — System Diagnostics

Administrator-only view of ARMS internals: live component status, provider
health, quota pressure, cache state, and per-location capability resolution.

ACCESS: restricted to the VCAG administrator profile. The panel exposes
provider identity, request volumes and configuration presence, none of which
belongs in an operator's brief.

DESIGN RULES
  - READ-ONLY. Nothing here mutates application state. Probes are explicit,
    operator-triggered actions, never run on page load.
  - NO SECRETS. Only presence/absence of credentials is ever reported.
  - NON-BLOCKING. Every check is wrapped; a failed check reports its own
    failure and never propagates an exception into the dashboard.
  - HONEST. "Unknown" is a valid status. Nothing is inferred from silence.
"""

from __future__ import annotations

import logging
import platform
import sys
import time
from datetime import datetime, timezone

logger = logging.getLogger("arms.diagnostics")

ADMIN_OPERATORS = ("VCAG",)

STATUS_OK = "OK"
STATUS_WARN = "DEGRADED"
STATUS_FAIL = "FAIL"
STATUS_OFF = "NOT CONFIGURED"
STATUS_UNKNOWN = "UNKNOWN"

_STATUS_COLOUR = {
    STATUS_OK: "#4ade80",
    STATUS_WARN: "#e8b04a",
    STATUS_FAIL: "#ff6b4a",
    STATUS_OFF: "#6B7280",
    STATUS_UNKNOWN: "#9CA3AF",
}


def is_admin(operator: str | None) -> bool:
    """True only for the VCAG administrator profile."""
    return bool(operator) and operator in ADMIN_OPERATORS


def status_colour(status: str) -> str:
    return _STATUS_COLOUR.get(status, "#9CA3AF")


# ---------------------------------------------------------------------------
# COMPONENT CHECKS — each returns (status, detail). Never raises.
# ---------------------------------------------------------------------------

def check_meteomatics() -> tuple:
    """Credential presence, circuit state, and discovered parameter gaps.
    Makes NO network call — reports in-process state only."""
    try:
        from modules.meteomatics_provider import (
            has_credentials, mm_circuit_open, _MM_CIRCUIT,
            _UNSUPPORTED_CACHE, _ELEV_CACHE, METEOMATICS_BATCH_SIZE,
        )
    except ImportError as e:
        return STATUS_FAIL, f"provider module unavailable: {e}"
    try:
        if not has_credentials():
            return STATUS_OFF, "no credentials in secrets"
        bits = [f"batch size {METEOMATICS_BATCH_SIZE}"]
        if mm_circuit_open():
            remain = max(0, _MM_CIRCUIT.get("open_until", 0) - time.time())
            return STATUS_WARN, (f"circuit OPEN, {remain:.0f}s remaining; "
                                 + "; ".join(bits))
        bits.append("circuit closed")
        if _UNSUPPORTED_CACHE:
            n_sites = len(_UNSUPPORTED_CACHE)
            n_par = sum(len(v) for v in _UNSUPPORTED_CACHE.values())
            bits.append(f"{n_par} unsupported param(s) mapped across "
                        f"{n_sites} site(s)")
        if _ELEV_CACHE:
            bits.append(f"{len(_ELEV_CACHE)} elevation(s) cached")
        return STATUS_OK, "; ".join(bits)
    except Exception as e:
        return STATUS_UNKNOWN, f"state read failed: {e}"


def probe_meteomatics_live(timeout: float = 10.0) -> tuple:
    """EXPLICIT live probe — one tiny authenticated request, bypassing cache
    and circuit. Only ever called from the diagnostic button."""
    import base64
    import urllib.request
    import urllib.error
    try:
        from modules.meteomatics_provider import _get_credentials
        creds = _get_credentials()
        if not creds:
            return STATUS_OFF, "no credentials configured"
        url = "https://api.meteomatics.com/now/t_2m:C/44.16,-77.38/json"
        auth = base64.b64encode(f"{creds[0]}:{creds[1]}".encode()).decode()
        req = urllib.request.Request(url, headers={
            "Authorization": f"Basic {auth}",
            "User-Agent": "VectorCheck-ARMS-diag/1.0"})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                ms = (time.time() - t0) * 1000
                return STATUS_OK, f"HTTP {r.status} in {ms:.0f} ms"
        except urllib.error.HTTPError as e:
            ms = (time.time() - t0) * 1000
            if e.code in (401, 403):
                return STATUS_FAIL, (f"HTTP {e.code} in {ms:.0f} ms — "
                                     "credentials or subscription state")
            if e.code == 429:
                return STATUS_FAIL, (f"HTTP 429 in {ms:.0f} ms — "
                                     "QUOTA EXHAUSTED")
            if e.code == 404:
                return STATUS_WARN, (f"HTTP 404 in {ms:.0f} ms — parameter "
                                     "coverage limit, service is healthy")
            return STATUS_FAIL, f"HTTP {e.code} in {ms:.0f} ms — server side"
        except Exception as e:
            ms = (time.time() - t0) * 1000
            return STATUS_FAIL, f"network failure after {ms:.0f} ms: {e}"
    except Exception as e:
        return STATUS_UNKNOWN, f"probe could not run: {e}"


def check_supabase() -> tuple:
    try:
        import streamlit as st
        cfg = st.secrets.get("supabase", {})
        if not (cfg.get("url") and cfg.get("key")):
            return STATUS_OFF, "no supabase credentials — JSON fallback in use"
        return STATUS_OK, "credentials present (connection is lazy)"
    except Exception as e:
        return STATUS_UNKNOWN, f"config read failed: {e}"


def check_secret(section: str, keys: tuple) -> tuple:
    """Presence-only check. NEVER returns or logs a secret value."""
    try:
        import streamlit as st
        cfg = st.secrets.get(section, {})
        missing = [k for k in keys if not cfg.get(k)]
        if not cfg:
            return STATUS_OFF, "section absent"
        if missing:
            return STATUS_WARN, f"missing key(s): {', '.join(missing)}"
        return STATUS_OK, f"{len(keys)} key(s) present"
    except Exception as e:
        return STATUS_UNKNOWN, f"read failed: {e}"


def check_location_capabilities(lat: float, lon: float) -> list:
    """What ARMS can actually deliver at this coordinate. This is the panel
    that explains 'why is X missing here' without guesswork."""
    rows = []
    try:
        from modules.ensemble_analysis import (
            _select_regional_model, _is_conus_coverage, _is_hrdps_coverage)
        reg, _ = _select_regional_model(lat, lon)
        rows.append(("Regional NWP",
                     STATUS_OK if reg != "Best Match" else STATUS_OFF,
                     reg if reg != "Best Match"
                     else "no regional high-res model covers this site"))
        rows.append(("HRDPS coverage",
                     STATUS_OK if _is_hrdps_coverage(lat, lon) else STATUS_OFF,
                     "in domain" if _is_hrdps_coverage(lat, lon)
                     else "outside 40-75N / 145-50W"))
        rows.append(("CONUS mesoscale",
                     STATUS_OK if _is_conus_coverage(lat, lon) else STATUS_OFF,
                     "HRRR available" if _is_conus_coverage(lat, lon)
                     else "HRRR out of domain"))
    except Exception as e:
        rows.append(("Model coverage", STATUS_UNKNOWN, str(e)))

    try:
        from modules.spatial_products import pick_star_view
        sat, cdn, sec, _b = pick_star_view(lat, lon)
        if sec == "NONE":
            rows.append(("Satellite", STATUS_OFF,
                         f"no geostationary coverage (nearest {sat})"))
        else:
            rows.append(("Satellite", STATUS_OK, f"{sat} · sector {sec}"))
    except Exception as e:
        rows.append(("Satellite", STATUS_UNKNOWN, str(e)))

    try:
        from modules.spatial_quad import (nearest_stations, station_in_range,
                                          beam_height_ft,
                                          STATION_MAX_RANGE_KM)
        near = [t for t in nearest_stations(lat, lon, 10)
                if station_in_range(t[2])]
        if near:
            sid, nm, km, _cc = near[0]
            bft = beam_height_ft(km)
            rows.append(("Single-site radar", STATUS_OK,
                         f"{len(near)} in range; nearest {sid} at {km:.0f} km, "
                         f"0.5° beam ≈ {bft:,.0f} ft"))
        else:
            rows.append(("Single-site radar", STATUS_OFF,
                         f"no catalogued site within "
                         f"{int(STATION_MAX_RANGE_KM)} km — composite only"))
    except Exception as e:
        rows.append(("Single-site radar", STATUS_UNKNOWN, str(e)))

    try:
        from modules.meteomatics_provider import (_surface_pressure_hpa,
                                                  _PRESSURE_LEVELS)
        # Elevation is not fetched here (no network in a status panel); the
        # levels shown are those a site at this pressure would retain.
        rows.append(("Isobaric levels", STATUS_OK,
                     f"{len(_PRESSURE_LEVELS)} standard levels; below-ground "
                     "levels are filtered by site elevation at fetch time"))
    except Exception as e:
        rows.append(("Isobaric levels", STATUS_UNKNOWN, str(e)))
    return rows


def check_runtime() -> list:
    """Interpreter, key library versions, and process uptime."""
    rows = [("Python", STATUS_OK, sys.version.split()[0]),
            ("Platform", STATUS_OK, platform.platform())]
    for mod in ("streamlit", "pandas", "numpy", "plotly", "folium",
                "supabase", "bcrypt"):
        try:
            m = __import__(mod)
            rows.append((mod, STATUS_OK, getattr(m, "__version__", "present")))
        except ImportError:
            rows.append((mod, STATUS_OFF, "not installed"))
        except Exception as e:
            rows.append((mod, STATUS_UNKNOWN, str(e)))
    return rows


def collect_all(lat: float, lon: float) -> dict:
    """Assembles the full diagnostic payload. Never raises."""
    out = {"generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ"),
           "providers": [], "config": [], "location": [], "runtime": []}
    try:
        out["providers"].append(("Meteomatics",) + check_meteomatics())
        out["providers"].append(("Open-Meteo", STATUS_OK,
                                 "keyless public API — no stored state"))
        out["providers"].append(("Supabase",) + check_supabase())
        out["config"].append(("[meteomatics]",) +
                             check_secret("meteomatics", ("user", "password")))
        out["config"].append(("[supabase]",) +
                             check_secret("supabase", ("url", "key")))
        out["config"].append(("[synoptic]",) +
                             check_secret("synoptic", ("token",)))
        out["config"].append(("[passwords]",) +
                             check_secret("passwords", ("VCAG",)))
        out["location"] = check_location_capabilities(lat, lon)
        out["runtime"] = check_runtime()
    except Exception as e:
        logger.warning("diagnostics collection partial failure: %s", e)
    return out


# ---------------------------------------------------------------------------
# DIAGNOSTICS WORKSPACE — full page, VCAG only
# ---------------------------------------------------------------------------
# The audit and endpoint scripts run as SUBPROCESSES, deliberately. audit.py
# installs a stub `streamlit` module into sys.modules so it can import ARMS
# modules headlessly; importing it in-process would clobber the live Streamlit
# session. Subprocess isolation also means a hung or crashing check can never
# take the dashboard down with it.

def _run_script(script_name: str, timeout: int = 120) -> tuple:
    """Runs a repo-root script and returns (returncode, combined_output)."""
    import os
    import subprocess
    import sys as _sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, script_name)
    if not os.path.exists(path):
        return -1, (f"{script_name} not found in the repository root. "
                    "Commit it alongside app.py to enable this check.")
    try:
        r = subprocess.run([_sys.executable, path], cwd=root,
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        return -1, f"{script_name} exceeded {timeout}s and was terminated."
    except Exception as e:
        return -1, f"{script_name} could not run: {type(e).__name__}: {e}"


def _status_row_html(name: str, status: str, detail: str) -> str:
    c = status_colour(status)
    return (f'<div style="display:flex;gap:10px;align-items:baseline;'
            f'padding:2px 0;">'
            f'<span style="min-width:170px;color:#E5E7EB;">{name}</span>'
            f'<span style="min-width:130px;color:{c};font-weight:600;">{status}</span>'
            f'<span style="color:#9CA3AF;">{detail}</span></div>')


def _mm_cell(check: dict | None) -> str:
    if not check:
        return "-"
    stt = check.get("status")
    return "network" if stt is None else str(stt)


def summarise_self_test(report: dict) -> list:
    """One row per model for the table. Pure function; tested offline."""
    rows = []
    for r in report.get("sources", []):
        tr = r.get("time_range", {})
        def avail(p):
            c = tr.get(p)
            if not c:
                return "-"
            return "yes" if c.get("status") == 200 and c.get("max") else f"no ({c.get('status')})"
        hz = r.get("horizon_72h", {})
        ds, dm = r.get("data_source", {}), r.get("data_model", {})
        usable = ds.get("status") == 200 and isinstance(ds.get("value"), (int, float)) \
            and ds.get("value") not in (-999, -888, -777, -666)
        rows.append({
            "Model": f"{r.get('label', '')} ({r.get('source')})",
            "Usable here": "YES" if usable else "no",
            "source=": _mm_cell(ds), "model=": _mm_cell(dm),
            "72 h query": f"{_mm_cell(hz)}; {hz.get('valid_steps', 0)}/{hz.get('steps', 0)} valid",
            "Last valid": (hz.get("last_valid") or "")[:16],
            "Run (init)": (r.get("init_date", {}).get("value") or "")[:16],
            "Weather code": avail("weather_code_1h:idx"),
            "Weather symbol": avail("weather_symbol_1h:idx"),
            "Visibility": avail("visibility:m"),
            "Gusts": avail("wind_gusts_10m_1h:kn"),
            "120 m wind": avail("wind_speed_120m:kn"),
        })
    return rows


def render_model_availability(st, lat: float, lon: float):
    """What the model catalogue resolved at this site: one row per model,
    the answer from each provider, and who serves it. Read-only, except the
    re-probe button, which clears the probe cache so the next page load asks
    both providers again (use after a licence change)."""
    try:
        from modules import model_catalog as cat
        from modules.meteomatics_provider import has_credentials, _get_credentials
        from modules.open_meteo_endpoints import build_url, has_paid_subscription
    except ImportError as e:
        st.warning(f"Model catalogue unavailable: {e}")
        return
    st.markdown("**Model availability at this site**")
    st.caption(
        f"Meteomatics credentials: {'yes' if has_credentials() else 'no'} · "
        f"Open-Meteo: {'paid customer API' if has_paid_subscription() else 'free API'} · "
        "probes cached 24 h when a model answers, 6 h when refused.")
    if st.button("Re-probe all models now", key="diagws_reprobe"):
        cat.clear_probe_cache()
        try:
            st.cache_data.clear()
        except Exception:
            pass
        st.success("Probe cache cleared. Reload the Dashboard to re-check every model.")
    try:
        rows = cat.resolve_all(lat, lon, _get_credentials() if has_credentials() else None,
                               build_url("forecast"))
    except Exception as e:
        st.error(f"Resolution failed: {type(e).__name__}: {e}")
        return
    table = [{
        "Model": r["label"], "Key": r["key"],
        "Served by": r["provider"] or "-",
        "Meteomatics": r["mm_state"] or "-",
        "Open-Meteo": r["om_state"] or "-",
        "Note": r["reason"],
    } for r in rows if r["reason"] != "outside the model's domain"]
    n_ok = sum(1 for r in rows if r["available"])
    st.markdown(f"{n_ok} models available here, of {len(table)} in domain.")
    st.dataframe(table, hide_index=True, use_container_width=True)


def render_meteomatics_self_test(st, lat: float, lon: float):
    """Admin button: run the vendor's own meta checks for every candidate
    model at this location. Read-only; spends a small number of queries."""
    st.caption(
        "Asks Meteomatics directly which models this account can use here, "
        "which parameters each model serves, how far ahead each runs, and "
        "which model run is behind the data. About 5 requests per model, "
        "17 models. Nothing is cached and nothing in the dashboard changes."
    )
    render_model_availability(st, lat, lon)
    st.markdown("---")
    if st.button("Run Meteomatics self-test", key="diagws_mm_selftest"):
        try:
            from modules.meteomatics_provider import run_meteomatics_self_test
            with st.spinner("Querying Meteomatics for every candidate model…"):
                report = run_meteomatics_self_test(lat, lon)
        except Exception as e:
            st.error(f"Self-test could not run: {type(e).__name__}: {e}")
            return
        if report.get("error"):
            st.warning(report["error"])
            return
        st.markdown(f"**{lat:.4f}, {lon:.4f}** · {report.get('generated_utc')} · "
                    f"{report.get('elapsed_s')} s")
        st.dataframe(summarise_self_test(report), hide_index=True, use_container_width=True)
        with st.expander("Account usage and limits (user_stats_json)"):
            st.json(report.get("user_stats", {}))
        import json as _json
        st.markdown("**Results to send to Claude** (per-model checks only, no account details)")
        st.code(_json.dumps({k: v for k, v in report.items() if k != "user_stats"},
                            indent=1, default=str), language="json")


def render_workspace(st, lat: float, lon: float):
    """Full diagnostics page. Caller must have already checked is_admin()."""
    st.markdown(
        '<div style="display:flex;align-items:baseline;gap:14px;margin-bottom:2px;">'
        '<span style="font-size:1.05rem;font-weight:600;color:#E5E7EB;'
        'letter-spacing:0.5px;">SYSTEM DIAGNOSTICS</span>'
        '<span style="font-size:0.7rem;color:#6B7280;">VCAG administrator '
        '· not visible to operators</span></div>',
        unsafe_allow_html=True,
    )

    tab_status, tab_mm, tab_audit, tab_ext = st.tabs(
        ["Live status", "Meteomatics self-test", "Code audit", "External endpoints"])

    # ---- METEOMATICS SELF-TEST ---------------------------------------------
    with tab_mm:
        render_meteomatics_self_test(st, lat, lon)

    # ---- LIVE STATUS -------------------------------------------------------
    with tab_status:
        diag = collect_all(lat, lon)
        st.caption(f"Snapshot {diag['generated']} · read-only · "
                   "credential presence only, never values")
        for title, rows in (("Providers", diag["providers"]),
                            ("Configuration", diag["config"]),
                            (f"Capabilities at {lat:.4f}, {lon:.4f}",
                             diag["location"]),
                            ("Runtime", diag["runtime"])):
            if not rows:
                continue
            st.markdown(f"**{title}**")
            st.markdown('<div style="font-size:0.78rem;line-height:1.6;">'
                        + "".join(_status_row_html(*r) for r in rows)
                        + "</div>", unsafe_allow_html=True)
            st.markdown("")

        st.markdown("---")
        if st.button("Run live Meteomatics probe", key="diagws_probe"):
            s, d = probe_meteomatics_live()
            st.markdown(
                f'<div style="font-size:0.85rem;color:{status_colour(s)};'
                f'font-weight:600;">{s} — {d}</div>', unsafe_allow_html=True)
        st.caption(
            "One authenticated request, bypassing cache and circuit breaker. "
            "429 = quota exhausted · 401/403 = credentials or subscription · "
            "404 = parameter coverage limit on a healthy service · "
            "timeout = network or outage."
        )

    # ---- CODE AUDIT --------------------------------------------------------
    with tab_audit:
        st.caption(
            "Tiered static and contract screening of the deployed code. "
            "Tier 0 static · Tier 1 degenerate-input contracts · Tier 2 "
            "location logic across 24 worldwide sites. Every check exists "
            "because a real bug reached production without it."
        )
        if st.button("Run code audit", key="diagws_audit"):
            with st.spinner("Running audit…"):
                rc, out = _run_script("audit.py", timeout=180)
            if rc == 0:
                st.success("Audit passed — no CRITICAL or HIGH findings.")
            elif rc < 0:
                st.warning(out)
            else:
                st.error("Audit found CRITICAL or HIGH findings — see below.")
            if out:
                st.code(out, language="text")
        st.caption(
            "Exit code is non-zero only on CRITICAL or HIGH findings, so this "
            "same script drops straight into CI unchanged."
        )

    # ---- EXTERNAL ENDPOINTS ------------------------------------------------
    with tab_ext:
        st.caption(
            "Third-party liveness. This is the only check that catches a "
            "vendor changing terms, paths or auth while ARMS code stays "
            "untouched — the failure mode that watermarked all four Spatial "
            "panes with no deploy. Run weekly and before any demo."
        )
        if st.button("Check external endpoints", key="diagws_endpoints"):
            with st.spinner("Contacting tile services, catalogs and listings…"):
                rc, out = _run_script("endpoint_check.py", timeout=180)
            if rc == 0:
                st.success("All external endpoints reachable and serving "
                           "expected content.")
            elif rc < 0:
                st.warning(out)
            else:
                st.error("One or more endpoints failed — a Spatial pane is "
                         "broken or silently degraded right now.")
            if out:
                st.code(out, language="text")
