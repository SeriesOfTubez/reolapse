#!/usr/bin/env python3
"""Tiny Flask app for browsing timelapse videos.

    python webapp/app.py            # development server, http://localhost:8080
    gunicorn -c webapp/gunicorn.conf.py   # how the systemd unit / Compose run it

Under Gunicorn there are several worker processes, so nothing a request needs
to remember may live only in this process: sessions and the failed-login window
are in SQLite (state_store.py) and every worker reloads config.yaml when it
changes on disk.
"""

import argparse
import concurrent.futures
import functools
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

import requests
import urllib3
import yaml
from flask import Flask, abort, jsonify, request, send_from_directory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from update_check import check_for_update  # noqa: E402
from common import (APP_ROOT, APP_VERSION, BUILD_LOCK_WAIT_MINUTES,  # noqa: E402
                    DEFAULT_CONFIG, WEBAPP_SETTINGS, build_lock_wait_minutes_valid,
                    camera_events_enabled, check_storage_writable, load_config,
                    local_today, newest_frame, read_build_status,
                    read_config_text, snapshots_dir, tzinfo_for, videos_dir,
                    webapp_setting, webapp_setting_valid, write_config_text)
from webapp.state_store import StateStore, StateStoreError, state_db_path  # noqa: E402

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

log = logging.getLogger("reolapse.web")

VIDEO_TYPES = ("daily", "yearly", "events")
US_ZIP_RE = re.compile(r"^\d{5}$")
ENV_VAR_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
CAMERA_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
# Convention (not enforced by ENV_VAR_RE, which accepts any valid env var
# name): password vars are discoverable in the Config page's dropdown when
# they're named REOLINK_PASSWORD or REOLINK_PASSWORD_<anything>.
PASSWORD_VAR_RE = re.compile(r"^REOLINK_PASSWORD(_\w+)?$")
MQTT_PASSWORD_VAR_RE = re.compile(r"^MQTT_PASSWORD(_\w+)?$")
MQTT_SLUG_RE = re.compile(r"^[a-z0-9_-]+$")

# Selectable accent colours: name -> hex. The CSS carries the full palette
# (webapp/static/css/app.css, one [data-accent="<name>"] block each); this
# table names the valid choices and a test keeps the hexes in step. An accent
# is only offered if its OKLCH hue sits at least 25 degrees from every
# semantic colour (danger/warning/success/info), so an accent can never be
# mistaken for a status.
ACCENT_COLORS = {
    "rose":      "#ee79a1",
    "tangerine": "#f0954c",
    "lime":      "#aace59",
    "teal":      "#39c9bc",
    "blue":      "#5b9cf5",
    "indigo":    "#7c8cf8",
    "violet":    "#a78bfa",
    "orchid":    "#d68be8",
    "graphite":  "#c9ccd3",  # neutral: no hue, so never read as a status
}
DEFAULT_ACCENT = "indigo"
# Names from before the palette changed. A config.yaml that still says
# "amber" keeps loading and validating; it is shown (and served) as the
# mapped colour, and the next save from the Config page writes the new name.
LEGACY_ACCENTS = {   # each old name -> the current accent nearest in hue
    "purple": "violet",
    "amber": "tangerine",
    "red": "tangerine",
    "yellow": "lime",
    "green": "teal",
}


def resolve_accent(name):
    """The accent to render for a configured name. Only ever returns a key of
    ACCENT_COLORS, so it is safe to put in an HTML attribute."""
    if isinstance(name, str):
        if name in ACCENT_COLORS:
            return name
        if name in LEGACY_ACCENTS:
            return LEGACY_ACCENTS[name]
    return DEFAULT_ACCENT


# Sent on every response. Nothing in the UI needs anything but its own origin:
# no inline script or style, no CDN, no framing.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "media-src 'self'; connect-src 'self'; font-src 'self'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}

REQUIRED_SECTIONS = ("capture", "storage", "daily_video", "yearly")


def video_path(cfg, camera, vtype, name):
    """Resolved path to one video, or None if any component is unsafe/unknown.

    Both the browse and delete routes resolve through this so they agree on
    exactly what a valid video path is: a known type, a config-shaped camera
    name, a bare .mp4 leaf with no directory part, and a final resolved path
    still inside videos_dir. The last check is belt-and-braces — the ones
    above already make traversal impossible — but it means a future caller
    can't reintroduce it by loosening one of them.
    """
    if vtype not in VIDEO_TYPES:
        return None
    if not CAMERA_NAME_RE.match(camera or ""):
        return None
    if not name.endswith(".mp4") or name != Path(name).name:
        return None
    root = videos_dir(cfg).resolve()
    path = (root / camera / vtype / name).resolve()
    return path if path.is_relative_to(root) else None

# Keep in sync with capture.py's MIN_INTERVAL_SECONDS — the floor on poll rate.
MIN_INTERVAL_SECONDS = 10

# Keep in sync with forecast.py's MAX_FORECAST_DAYS — Open-Meteo's ceiling.
MAX_FORECAST_DAYS = 10

# --- Config-page authentication --------------------------------------------
# A single optional passcode (no username) gates the Config page and its
# write/scan endpoints. It's opt-in: with no passcode set, everything behaves
# exactly as before and the whole app stays unauthenticated. See the Security
# section of the README.
SESSION_COOKIE = "reolapse_session"
MIN_PASSCODE_LEN = 4
# Session length and the lockout (max failures per window) are the optional
# `webapp:` settings session_hours / login_max_failures / login_window_seconds
# (defaults 12h, 10, 300s; see common.WEBAPP_SETTINGS). The lockout can't be
# switched off: every minimum is at least 1.
# scrypt work factors. n*r*128 bytes of memory (~16 MiB here); maxmem must
# clear that. Encoded into each hash so these can change without breaking
# passcodes set under the old values.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
SCRYPT_MAXMEM = 64 * 1024 * 1024


def hash_passcode(passcode):
    """One-way hash of a Config-page passcode for storage in config.yaml.

    A hash is safe to keep in config.yaml (unlike a camera password, which
    must stay reversible to authenticate to the device): it can't be used to
    log in and reversing it means an offline crack. Salt and work factors are
    encoded in the returned string so verify() is self-describing.
    """
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(passcode.encode("utf-8"), salt=salt, n=SCRYPT_N,
                        r=SCRYPT_R, p=SCRYPT_P, dklen=32, maxmem=SCRYPT_MAXMEM)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_passcode(passcode, stored):
    """Constant-time check of a passcode against a stored hash_passcode() str.
    Returns False for any malformed/unknown hash rather than raising."""
    try:
        scheme, n, r, p, salt_hex, hash_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = bytes.fromhex(hash_hex)
        dk = hashlib.scrypt(passcode.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                            n=int(n), r=int(r), p=int(p), dklen=len(expected),
                            maxmem=SCRYPT_MAXMEM)
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


def available_password_vars():
    """Names (never values) of loaded env vars that look like camera
    passwords, for the Config page's password dropdown. .env is already
    loaded into os.environ by load_config() at process startup, so this is
    just a filtered read of what's already there — no file access, no
    secret ever leaves this function.
    """
    return sorted(k for k in os.environ if PASSWORD_VAR_RE.match(k))


def available_mqtt_password_vars():
    """Same idea as available_password_vars, for the MQTT broker password
    (names only, MQTT_PASSWORD or MQTT_PASSWORD_<anything>)."""
    return sorted(k for k in os.environ if MQTT_PASSWORD_VAR_RE.match(k))


def config_warnings(cfg):
    """Cheap, network-free config sanity checks surfaced in the web UI."""
    warnings = []
    ecfg = cfg.get("events") or {}
    if ecfg.get("weather_enabled"):
        zip_code = str(ecfg.get("zip") or ecfg.get("zip_code") or "").strip()
        has_latlon = ecfg.get("latitude") is not None and ecfg.get("longitude") is not None
        if not has_latlon and not zip_code:
            warnings.append(
                "events.weather_enabled is true but no location is set — add "
                "events.zip or events.latitude/longitude. Storm/snow tagging "
                "is currently disabled."
            )
        elif zip_code and not has_latlon and not US_ZIP_RE.match(zip_code):
            warnings.append(
                f'events.zip "{zip_code}" doesn\'t look like a valid 5-digit '
                "US ZIP code — weather tagging may not be resolving a location."
            )
    mcfg = cfg.get("mqtt") or {}
    if isinstance(mcfg, dict) and mcfg.get("enabled"):
        import mqtt_publisher
        host = str(mcfg.get("host") or "").strip()
        if mqtt_publisher.ha_internal_host(host):
            # A warning, not a validation error: it is correct for something
            # running *inside* Home Assistant, just not for a separate host.
            warnings.append(f'mqtt.host "{host}" {mqtt_publisher.HA_INTERNAL_HINT}.')
    return warnings


def validate_config(cfg):
    """Light structural validation before writing config.yaml. Not a full
    schema check — just enough to catch the mistakes that would otherwise
    break capture/build silently or, worse, leak a real secret into the file.
    """
    problems = []
    if not isinstance(cfg, dict):
        return ["top level must be a mapping"]

    cameras = cfg.get("cameras")
    if not isinstance(cameras, list):
        problems.append("cameras must be a list")
    else:
        seen_names = set()
        for i, cam in enumerate(cameras):
            if not isinstance(cam, dict):
                problems.append(f"cameras[{i}] must be a mapping")
                continue
            for key in ("name", "host", "channel", "username", "password"):
                if not cam.get(key) and cam.get(key) != 0:
                    problems.append(f"cameras[{i}] missing '{key}'")
            name = str(cam.get("name", ""))
            if name and not CAMERA_NAME_RE.match(name):
                problems.append(f"cameras[{i}].name {name!r} must be letters/digits/dashes only")
            if name in seen_names:
                problems.append(f"cameras[{i}].name {name!r} is used more than once")
            seen_names.add(name)
            pw = str(cam.get("password", ""))
            if pw and not ENV_VAR_RE.match(pw):
                problems.append(
                    f"cameras[{i}].password must reference an environment variable "
                    f"like \"${{VAR_NAME}}\" (never a literal secret) — set the real "
                    f"value in .env. Got: {pw!r}"
                )
            cam_dl = cam.get("daylight_window")
            if cam_dl is not None and not isinstance(cam_dl, dict):
                problems.append(f"cameras[{i}].daylight_window must be a mapping")
            elif cam_dl:
                mode = cam_dl.get("mode")
                if mode is not None and str(mode).strip().lower() not in ("day", "night"):
                    problems.append(f'cameras[{i}].daylight_window.mode must be "day" or "night"')
            cam_interval = cam.get("interval_seconds")
            if cam_interval is not None:
                if isinstance(cam_interval, bool) or not isinstance(cam_interval, (int, float)):
                    problems.append(f"cameras[{i}].interval_seconds must be a number")
                elif cam_interval < MIN_INTERVAL_SECONDS:
                    problems.append(
                        f"cameras[{i}].interval_seconds must be at least {MIN_INTERVAL_SECONDS} "
                        "(faster polling risks overloading the camera/NVR)")
            cam_events = cam.get("events_enabled")
            if cam_events is not None and not isinstance(cam_events, bool):
                problems.append(f"cameras[{i}].events_enabled must be true or false")
            cam_incl = cam.get("include_events_in_daily")
            if cam_incl is not None and not isinstance(cam_incl, bool):
                problems.append(f"cameras[{i}].include_events_in_daily must be true or false")

    for section in REQUIRED_SECTIONS:
        if not isinstance(cfg.get(section), dict):
            problems.append(f"missing or invalid '{section}' section")

    accent = (cfg.get("webapp") or {}).get("accent_color")
    if accent and accent not in ACCENT_COLORS and accent not in LEGACY_ACCENTS:
        problems.append(f"webapp.accent_color {accent!r} must be one of {sorted(ACCENT_COLORS)}")

    include_events = (cfg.get("daily_video") or {}).get("include_events")
    if include_events is not None and not isinstance(include_events, bool):
        problems.append("daily_video.include_events must be true or false")

    web = cfg.get("webapp")
    if isinstance(web, dict):
        for key, (_default, lo, hi) in WEBAPP_SETTINGS.items():
            if key in web and not webapp_setting_valid(key, web[key]):
                problems.append(f"webapp.{key} must be a whole number between {lo} and {hi}")

    pw_hash = (cfg.get("webapp") or {}).get("config_passcode_hash")
    if pw_hash is not None and not isinstance(pw_hash, str):
        problems.append("webapp.config_passcode_hash must be a string (set it via the Config page, not by hand)")

    dl_mode = ((cfg.get("capture") or {}).get("daylight_window") or {}).get("mode")
    if dl_mode is not None and str(dl_mode).strip().lower() not in ("day", "night"):
        problems.append('capture.daylight_window.mode must be "day" or "night"')

    tzname = (cfg.get("capture") or {}).get("timezone")
    if tzname and tzinfo_for(tzname) is None:
        problems.append(f"capture.timezone {tzname!r} is not a valid IANA time zone "
                        '(e.g. "America/Chicago") — leave it blank to auto-detect')

    # Storm-detection thresholds: any non-negative number. A bad value here
    # would otherwise fail open (fall back to the default) and quietly not do
    # what the user asked.
    for key in ("storm_cape_min", "storm_precip_mm", "storm_gust_kmh",
                "wind_gust_kmh", "stale_grace_minutes", "forecast_snow_cm_min", "snow_cm_min"):
        val = (cfg.get("events") or {}).get(key)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            problems.append(f"events.{key} must be a number")
        elif val < 0:
            problems.append(f"events.{key} must not be negative")

    # Set by the Config page's Video quality slider; 0 = uncapped.
    bitrate = (cfg.get("daily_video") or {}).get("max_bitrate_mbps")
    if bitrate is not None:
        if isinstance(bitrate, bool) or not isinstance(bitrate, (int, float)):
            problems.append("daily_video.max_bitrate_mbps must be a number")
        elif bitrate < 0:
            problems.append("daily_video.max_bitrate_mbps must not be negative (0 = uncapped)")

    # events_video: only the new/changed keys — adding checks for pre-existing
    # fps/crf/preset would be scope creep, a behaviour change unrelated to
    # this feature.
    evcfg = cfg.get("events_video") or {}
    for key in ("min_seconds", "min_frames", "gap_minutes"):
        val = evcfg.get(key)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            problems.append(f"events_video.{key} must be a number")
        elif val < 0:
            problems.append(f"events_video.{key} must not be negative")

    gap_by_tag = evcfg.get("gap_minutes_by_tag")
    if gap_by_tag is not None:
        if not isinstance(gap_by_tag, dict):
            problems.append("events_video.gap_minutes_by_tag must be a mapping")
        else:
            for tag, val in gap_by_tag.items():
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    problems.append(f"events_video.gap_minutes_by_tag[{tag!r}] must be a number")
                elif val < 0:
                    problems.append(f"events_video.gap_minutes_by_tag[{tag!r}] must not be negative")

    # The Forecast tab's window. Open-Meteo serves 10 days and no more, so a
    # larger number would silently be clamped rather than do what was asked.
    days = (cfg.get("events") or {}).get("forecast_days")
    if days is not None:
        if isinstance(days, bool) or not isinstance(days, int):
            problems.append("events.forecast_days must be a whole number")
        elif not 1 <= days <= MAX_FORECAST_DAYS:
            problems.append(f"events.forecast_days must be between 1 and {MAX_FORECAST_DAYS} "
                            "(the forecast APIs don't reach further out)")

    # A bad value would silently fall back to the default inside the build, so
    # say so here instead.
    stale = (cfg.get("storage") or {}).get("stale_build_cleanup_hours")
    if stale is not None and (isinstance(stale, bool) or not isinstance(stale, (int, float))
                              or stale < 0):
        problems.append("storage.stale_build_cleanup_hours must be a number of hours, "
                        "0 or more (0 turns the cleanup off)")
    wait = (cfg.get("storage") or {}).get("build_lock_wait_minutes")
    if wait is not None and not build_lock_wait_minutes_valid(wait):
        problems.append("storage.build_lock_wait_minutes must be a whole number of "
                        f"minutes between {BUILD_LOCK_WAIT_MINUTES[1]} and "
                        f"{BUILD_LOCK_WAIT_MINUTES[2]}")
    problems += validate_mqtt(cfg.get("mqtt"))

    # Minimum poll interval — faster than this risks overloading the camera/NVR.
    for path, val in (("capture.interval_seconds", (cfg.get("capture") or {}).get("interval_seconds")),
                      ("events.burst_interval_seconds", (cfg.get("events") or {}).get("burst_interval_seconds"))):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        if val < MIN_INTERVAL_SECONDS:
            problems.append(f"{path} must be at least {MIN_INTERVAL_SECONDS} seconds "
                            "— faster polling can overload the camera/NVR")

    return problems


def validate_mqtt(m):
    """Problems with the optional `mqtt` section (Home Assistant publishing)."""
    if m is None:
        return []
    if not isinstance(m, dict):
        return ["mqtt must be a mapping"]
    problems = []
    for key in ("enabled", "tls"):
        if m.get(key) is not None and not isinstance(m.get(key), bool):
            problems.append(f"mqtt.{key} must be true or false")
    for key in ("host", "username", "tls_ca", "base_url", "client_id"):
        if m.get(key) is not None and not isinstance(m.get(key), str):
            problems.append(f"mqtt.{key} must be text")
    if m.get("enabled") and not str(m.get("host") or "").strip():
        problems.append("mqtt.host is required when MQTT is enabled")
    port = m.get("port")
    if port is not None and (isinstance(port, bool) or not isinstance(port, int)
                             or not 1 <= port <= 65535):
        problems.append("mqtt.port must be a whole number between 1 and 65535")
    pw = m.get("password")
    if pw and not (isinstance(pw, str) and ENV_VAR_RE.match(pw)):
        problems.append('mqtt.password must reference an environment variable like '
                        '"${MQTT_PASSWORD}" (never a literal secret) — set the real '
                        "value in .env")
    node = m.get("node_id")
    if node is not None and not (isinstance(node, str) and MQTT_SLUG_RE.match(node)):
        problems.append("mqtt.node_id may only contain a-z, 0-9, '_' and '-'")
    prefix = m.get("discovery_prefix")
    if prefix is not None and not (isinstance(prefix, str) and re.match(
            r"^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$", prefix.strip("/"))):
        problems.append("mqtt.discovery_prefix may only contain letters, digits, '_', '-' "
                        "and '/' between levels")
    base = m.get("base_url")
    if base and not (isinstance(base, str) and re.match(r"^https?://\S+$", base.strip())):
        problems.append("mqtt.base_url must start with http:// or https://")
    interval = m.get("publish_interval_seconds")
    if interval is not None:
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            problems.append("mqtt.publish_interval_seconds must be a number")
        elif interval < MIN_INTERVAL_SECONDS:
            problems.append(f"mqtt.publish_interval_seconds must be at least "
                            f"{MIN_INTERVAL_SECONDS}")
    return problems


def local_subnet_prefix():
    """Best-effort /24 prefix of this machine's primary local IP, e.g.
    "192.168.1". A UDP "connect" never actually sends a packet — it just
    asks the OS to pick the outbound interface/route, which is all this
    needs, so it works even with no real internet access.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    finally:
        s.close()
    return ".".join(ip.split(".")[:3])


def probe_reolink_ip(ip, port_timeout=0.6, http_timeout=3):
    """Unauthenticated check: does something Reolink-API-shaped answer here?

    A real Reolink device answers GetDevInfo with a structured JSON error
    ("please login first") even with no credentials — that shape is what we
    match on, not success, since we don't have credentials yet at this stage.
    """
    for scheme, port in (("https", 443), ("http", 80)):
        try:
            with socket.create_connection((ip, port), timeout=port_timeout):
                pass
        except OSError:
            continue
        try:
            # verify=False: Reolink devices ship self-signed certs (same
            # tradeoff as capture.py's verify_ssl option, documented in the
            # README) - and this is a discovery probe to an IP with no prior
            # trust anyway, on the LAN this app already requires.
            r = requests.post(  # nosemgrep: disabled-cert-validation
                f"{scheme}://{ip}/cgi-bin/api.cgi?cmd=GetDevInfo",
                json=[{"cmd": "GetDevInfo", "action": 0, "param": {}}],
                timeout=http_timeout, verify=False,
            )
            body = r.json()
            if isinstance(body, list) and body and body[0].get("cmd") == "GetDevInfo":
                return {"ip": ip, "https": scheme == "https"}
        except Exception:
            pass
    return None


def identify_reolink_device(host, username, password, https=True, timeout=10):
    """Authenticated GetDevInfo (+ GetChannelstatus for NVRs) — this is the
    step that actually reveals model/name/channels, which the unauthenticated
    scan can't. Only called when the user supplies credentials for one
    specific discovered IP, never during the scan itself.
    """
    scheme = "https" if https else "http"
    base = f"{scheme}://{host}/cgi-bin/api.cgi"

    def call(cmd, param, token=None):
        params = {"cmd": cmd, "user": username, "password": password}
        if token:
            params["token"] = token
        # verify=False: same self-signed-cert tradeoff as above.
        r = requests.post(  # nosemgrep: disabled-cert-validation
            base, params=params,
            json=[{"cmd": cmd, "action": 0, "param": param}],
            timeout=timeout, verify=False)
        return r.json()[0]

    token = None
    try:
        res = call("Login", {"User": {"userName": username, "password": password}})
        if res.get("code") != 0:
            return {"error": res.get("error", {}).get("detail", "login failed")}
        token = res["value"]["Token"]["name"]

        info = call("GetDevInfo", {}, token)["value"]["DevInfo"]
        result = {
            "model": info.get("model"),
            "name": info.get("name"),
            "channel_count": info.get("channelNum", 1),
            "channels": [],
        }
        if result["channel_count"] and result["channel_count"] > 1:
            status = call("GetChannelstatus", {}, token)
            for ch in status.get("value", {}).get("status", []):
                if ch.get("online"):
                    result["channels"].append({"channel": ch["channel"], "name": ch.get("name", "")})
        return result
    except Exception as exc:
        return {"error": str(exc)}
    finally:
        if token:
            try:
                call("Logout", {}, token)
            except Exception:
                pass


CAPTURE_UNIT = "reolapse-capture.service"
WEB_UNIT = "reolapse-web.service"

# Restart-from-UI works without sudo or polkit: the web unit owns this runtime
# directory (RuntimeDirectory=reolapse) and a root-owned systemd path unit
# (reolapse-restart.path) watches the trigger file inside it. Writing to the
# file is the whole request; systemd does the restart as root, and this process
# can do nothing else with that privilege. Module-level so tests can redirect it.
RESTART_TRIGGER_DIR = Path("/run/reolapse")
RESTART_TRIGGER_NAME = "restart"
# Wait before writing the trigger so this request's HTTP response reaches the
# browser before the web service is killed by the restart. Patchable to 0.
RESTART_DELAY = 1.5


def capture_active_since():
    """When the capture service last entered the active state, as systemd
    reports it (e.g. "Sat 2026-12-05 20:31:07 CST"), or None if unknown.
    `systemctl show` is unprivileged. Used to tell the user whether a restart
    actually restarted capture."""
    if not shutil.which("systemctl"):
        return None
    try:
        out = subprocess.run(
            ["systemctl", "show", "-p", "ActiveEnterTimestamp", "--value", CAPTURE_UNIT],
            capture_output=True, timeout=5, text=True, check=True).stdout.strip()
    except Exception:
        return None
    return out or None


def request_restart(delay=None):
    """Ask systemd to restart capture and web by touching the trigger file.

    Returns (ok, message). The write happens from a background thread after
    `delay` seconds (default RESTART_DELAY) so the HTTP response gets out
    before this very process is restarted. Needs the units from install.sh /
    upgrade.sh; otherwise returns an explanatory error and writes nothing.
    """
    if not shutil.which("systemctl"):
        return False, ("systemctl not found — restart-from-UI only works on a systemd "
                       "Linux host, not Docker. Run `docker compose restart` instead.")
    trigger_dir = RESTART_TRIGGER_DIR
    if not (trigger_dir.is_dir() and os.access(trigger_dir, os.W_OK)):
        return False, (f"{trigger_dir} is missing or not writable, so the restart request "
                       "can't be delivered. Restart-from-UI needs the systemd units that "
                       "install.sh / upgrade.sh set up — re-run upgrade.sh, or restart "
                       f"{CAPTURE_UNIT} and {WEB_UNIT} by hand from a shell on the host.")
    wait = RESTART_DELAY if delay is None else delay
    trigger = trigger_dir / RESTART_TRIGGER_NAME

    def _write_trigger():
        time.sleep(wait)
        try:
            # Content changes every time, and PathChanged fires on close-after-write.
            trigger.write_text(f"{time.time()}\n", encoding="utf-8")
        except OSError:
            log.exception("could not write the restart trigger %s", trigger)

    threading.Thread(target=_write_trigger, daemon=True).start()
    return True, f"{CAPTURE_UNIT} and {WEB_UNIT} are restarting"


def _config_signature(path):
    """(mtime_ns, size, inode) of config.yaml, or None if it can't be stat'd.
    Cheap enough to take on every request; an in-place rewrite always changes
    mtime_ns, and an editor's rename-over changes the inode."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def recording_view(cfg):
    """The slice of the config the Forecast tab's "Records" chips judge against
    (model.js wouldRecord). Config-shaped on purpose, so the same function
    works on a full config. Only what the decision reads: tag lists, the
    thresholds, the burst interval and each camera's name and opt-out."""
    ev = cfg.get("events") or {}
    keys = ("weather_enabled", "burst_tags", "burst_interval_seconds",
            "storm_cape_min", "storm_precip_mm", "storm_gust_kmh", "wind_gust_kmh",
            "snow_cm_min")
    return {
        "events": {k: ev[k] for k in keys if k in ev},
        "events_video": {"tags": list((cfg.get("events_video") or {}).get("tags") or [])},
        "cameras": [{"name": str(c.get("name")),
                     "events_enabled": camera_events_enabled(cfg, c)}
                    for c in cfg.get("cameras") or [] if isinstance(c, dict) and c.get("name")],
    }


def create_app(cfg, config_path=None):
    app = Flask(__name__, static_folder="static")
    # Mutable so a config change can update what every route sees without
    # restarting this process. "sig" is the on-disk signature of the config
    # currently loaded; "bad_sig" the last one that failed to load. capture.py/
    # build_timelapse.py are separate processes and still need a restart.
    path = Path(config_path) if config_path else None
    state = {"cfg": cfg, "path": path,
             "sig": _config_signature(path) if path else None, "bad_sig": None}
    reload_lock = threading.Lock()

    # Sessions and the failed-login window live in SQLite so every Gunicorn
    # worker sees the same ones (see state_store.py). The file location is
    # fixed from the STARTUP config: changing storage.root on the Config page
    # doesn't move it until the web service restarts. Nothing touches the file
    # while no passcode is set.
    store = StateStore(state_db_path(cfg))

    def reload_config_if_changed():
        """Pick up a config.yaml changed by another worker or a hand-edit.

        Double-checked under a per-process lock so concurrent threads reload
        once. A file that fails to load keeps the last good config; it is
        logged once per bad signature and not retried until the file changes
        again (retrying every request would just re-log the same error).
        """
        if state["path"] is None:
            return
        sig = _config_signature(state["path"])
        if sig is None or sig in (state["sig"], state["bad_sig"]):
            return
        with reload_lock:
            sig = _config_signature(state["path"])
            if sig is None or sig in (state["sig"], state["bad_sig"]):
                return
            try:
                new_cfg = load_config(str(state["path"]))
            except (Exception, SystemExit) as exc:
                state["bad_sig"] = sig
                log.error("config.yaml changed on disk but could not be loaded; "
                          "keeping the previous config until it is fixed: %s", exc)
                return
            state["cfg"], state["sig"], state["bad_sig"] = new_cfg, sig, None
            log.info("reloaded %s after it changed on disk (worker %s)",
                     state["path"], os.getpid())

    @app.before_request
    def pick_up_config_changes():
        # Static assets never read config; everything else (including "/" and
        # /api/*) must see the current one.
        if not request.path.startswith("/static/"):
            reload_config_if_changed()

    def adopt_saved_config():
        """Load the config this worker just wrote and record its signature
        (taken BEFORE the load, so a later write still triggers a reload)."""
        sig = _config_signature(state["path"])
        state["cfg"] = load_config(str(state["path"]))
        state["sig"], state["bad_sig"] = sig, None

    def passcode_hash():
        return ((state["cfg"].get("webapp") or {}).get("config_passcode_hash") or "").strip()

    def auth_enabled():
        return bool(passcode_hash())

    def session_ttl():
        return webapp_setting(state["cfg"], "session_hours") * 3600

    def new_session():
        token = secrets.token_urlsafe(32)
        store.add_session(token, session_ttl())
        return token

    def session_valid():
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return False
        try:
            return store.session_valid(token)
        except StateStoreError:
            return False          # fail closed; the store already logged why

    def clear_sessions():
        store.clear_sessions()

    def store_unavailable(exc):
        return jsonify({"error": f"the login state database {store.path} is unavailable "
                                 "(see the web service log); logins are refused until it "
                                 "is fixed"}), 503

    def set_session_cookie(resp, token):
        # No secure=True: LAN deployments run plain HTTP with no TLS. SameSite
        # =Lax still blocks the cookie on cross-site POST/fetch, so a malicious
        # off-origin page can't ride the session to the write endpoints.
        resp.set_cookie(SESSION_COOKIE, token, max_age=session_ttl(),
                        httponly=True, samesite="Lax")
        return resp

    def require_config_auth(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            if auth_enabled() and not session_valid():
                return jsonify({"error": "authentication required for the Config page",
                                "auth_required": True}), 401
            return fn(*args, **kwargs)
        return wrapper

    @app.after_request
    def add_security_headers(resp):
        for name, value in SECURITY_HEADERS.items():
            resp.headers[name] = value
        return resp

    @app.get("/")
    def index():
        cfg = state["cfg"]
        html = (Path(app.static_folder) / "index.html").read_text(encoding="utf-8")
        # Both values come from fixed sets (a key of ACCENT_COLORS, the release
        # version), never from raw config text.
        accent = resolve_accent((cfg.get("webapp") or {}).get("accent_color"))
        html = (html.replace("__ACCENT__", accent)
                    .replace("__ASSET_VERSION__", quote(APP_VERSION, safe="")))
        return html, 200, {"Content-Type": "text/html; charset=utf-8"}

    @app.get("/api/videos")
    def list_videos():
        cfg = state["cfg"]
        video_root = videos_dir(cfg)
        videos = []
        if video_root.exists():
            for cam_dir in sorted(video_root.iterdir()):
                if not cam_dir.is_dir():
                    continue
                for vtype in VIDEO_TYPES:
                    type_dir = cam_dir / vtype
                    if not type_dir.is_dir():
                        continue
                    for f in type_dir.glob("*.mp4"):
                        stat = f.stat()
                        videos.append({
                            "camera": cam_dir.name,
                            "type": vtype,
                            "label": f.stem,
                            "url": f"/videos/{cam_dir.name}/{vtype}/{f.name}",
                            "size_mb": round(stat.st_size / 1e6, 1),
                        })
        videos.sort(key=lambda v: (v["camera"], v["type"], v["label"]), reverse=True)
        return jsonify({
            "cameras": sorted({v["camera"] for v in videos}),
            "videos": videos,
            "warnings": config_warnings(cfg),
            "version": APP_VERSION,
        })

    @app.get("/api/build-status")
    def build_status():
        # Polled by the UI to show a "building videos…" indicator. Cheap: reads
        # one small JSON file the build process writes.
        return jsonify(read_build_status(state["cfg"]))

    @app.get("/api/forecast")
    def forecast_upcoming():
        """Upcoming storm/snow/moon events for the Forecast tab.

        Cached in forecast.py (30 min), so a page load costs nothing and the
        free weather APIs aren't hammered. Degrades rather than fails: no
        location or a dead API still returns 200 with the moon events and a
        warning, because a half-forecast is worth showing.
        """
        import forecast as forecast_mod
        cfg = state["cfg"]
        configured = (cfg.get("events") or {}).get("forecast_days")
        try:
            days = int(request.args.get(
                "days", configured or forecast_mod.DEFAULT_FORECAST_DAYS))
        except (TypeError, ValueError):
            days = forecast_mod.DEFAULT_FORECAST_DAYS
        cache_dir = Path(cfg["storage"]["root"]) / "ephemeris"
        try:
            payload = dict(forecast_mod.get_forecast(cfg, cache_dir, days))
            # What the "Records" chips need to say whether an event would
            # trigger a recording. Nothing secret: tag lists, thresholds and
            # camera names, all of which /api/videos and the page already show.
            payload["recording"] = recording_view(cfg)
            return jsonify(payload)
        except Exception:
            # Only reached when there's nothing cached to fall back on either.
            # The exception text stays in the log: this route needs no login,
            # and fetch errors quote URLs that carry the location.
            log.exception("forecast unavailable")
            return jsonify({"error": "forecast unavailable, see the web service log", "days": [],
                            "warnings": [], "sources": {}}), 503

    @app.get("/api/update-check")
    def update_check():
        # Cached at module level (check_for_update), so this costs nothing on
        # a normal page load — see the comment on GITHUB_RELEASES_LATEST_URL.
        return jsonify(check_for_update())

    @app.get("/api/storage")
    def storage():
        stats_path = state["cfg"]["storage"]["root"] / "storage_stats.json"
        if not stats_path.exists():
            return jsonify({"generated_at": None, "cameras": {}, "system": {}})
        return jsonify(json.loads(stats_path.read_text(encoding="utf-8")))

    @app.post("/api/storage/refresh")
    def storage_refresh():
        """Recompute the storage stats on demand.

        The stats file is otherwise only rewritten at the very end of a daily
        build, so whenever a build fails -- or a disk fills up, or gets
        expanded -- the Storage tab sits on numbers that can be days stale,
        which is exactly when accurate free space matters most. POST rather
        than GET so SameSite=Lax keeps it unreachable from another origin.
        """
        try:
            import storage_stats
            storage_stats.write_stats(state["cfg"])
        except Exception as exc:
            log.exception("manual storage stats refresh failed")
            return jsonify({"error": f"could not refresh storage stats: {exc}"}), 500
        return storage()

    def resolved_tz():
        """The same timezone resolution capture and the builds use, so a date
        here means the same local day it does everywhere else. cfg has no
        top-level 'timezone' key -- it is capture.timezone, with auto-detect
        as the fallback."""
        import events
        return tzinfo_for(events.resolve_timezone(state["cfg"]))

    @app.get("/api/availability")
    def availability_report():
        """Per-camera capture availability for the last N days.

        Reconstructed from the frames on disk rather than a running counter, so
        it covers history from before any of this existed -- including the days
        a full disk ate.
        """
        try:
            days = max(1, min(60, int(request.args.get("days", 14))))
        except (TypeError, ValueError):
            days = 14
        cfg = state["cfg"]
        try:
            import availability
            return jsonify(availability.report(cfg, days=days, tz=resolved_tz()))
        except Exception as exc:
            log.exception("availability report failed")
            return jsonify({"error": str(exc), "days": []}), 500

    @app.post("/api/build")
    @require_config_auth
    def start_build():
        """Start a daily build for one date, or a yearly build for one year,
        detached.

        Deliberately not routed through the systemd units: reolapse-daily runs
        a bare `daily` with no --date, which is exactly the case that cannot
        rebuild a past day, and reolapse-yearly only on its weekly timer. This
        process already runs as the same user out of the same venv, so it can
        spawn the build directly -- no privilege escalation of any kind.

        Detached because a build outlives its request by an order of magnitude;
        progress is reported through build_status.json like any other build.
        """
        payload = request.get_json(silent=True) or {}
        kind = str(payload.get("kind") or "daily").strip()
        camera = (str(payload.get("camera") or "")).strip() or None
        cfg = state["cfg"]
        today = local_today(resolved_tz())

        if kind == "daily":
            try:
                date = dt.date.fromisoformat(str(payload.get("date") or "").strip())
            except ValueError:
                return jsonify({"error": "date must be YYYY-MM-DD"}), 400
            if date > today:
                return jsonify({"error": "that date is in the future"}), 400
            label = date.isoformat()
            args = ["daily", "--date", label]
        elif kind == "yearly":
            try:
                year = int(payload.get("year"))
            except (TypeError, ValueError):
                return jsonify({"error": "year must be a number"}), 400
            if not 2000 <= year <= today.year:
                return jsonify({"error": "year out of range"}), 400
            label = str(year)
            # --force: someone asking for this year by hand has already
            # decided it is worth rendering, however few days it holds.
            args = ["yearly", "--year", label, "--force"]
        else:
            return jsonify({"error": "kind must be daily or yearly"}), 400
        names = [c["name"] for c in cfg.get("cameras") or []]
        if camera and camera not in names:
            return jsonify({"error": f"unknown camera: {camera}"}), 400

        # One build at a time: two concurrent encodes on a small host is how
        # you turn a slow build into a swapping one, and they would fight over
        # the same output paths.
        status = read_build_status(cfg)
        if status.get("state") == "running":
            return jsonify({"error": "a build is already running",
                            "status": status}), 409

        # Deliberately no --wait: the person clicking gets the 409 above, and a
        # request that loses the tiny race between that check and the build's own
        # lock is refused by build_timelapse (exit 75). Known gap: this request
        # has already answered "started", and the UI then simply shows the other
        # build as running.
        cmd = [sys.executable, str(APP_ROOT / "build_timelapse.py"), *args]
        if camera:
            cmd += ["--camera", camera]
        if state["path"]:
            cmd += ["--config", str(state["path"])]
        try:
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except Exception as exc:
            log.exception("failed to launch %s build for %s", kind, label)
            return jsonify({"error": f"could not start the build: {exc}"}), 500
        log.info("manual %s build started for %s (%s)", kind, label,
                 camera or "all cameras")
        return jsonify({"started": True, "kind": kind, "label": label,
                        "date": label if kind == "daily" else None,
                        "camera": camera})

    @app.get("/api/config")
    @require_config_auth
    def get_config():
        if not state["path"]:
            return jsonify({"error": "no config file path known"}), 400
        if not state["path"].exists():
            return jsonify({"error": f"{state['path']} does not exist"}), 404
        # Parse the file directly (NOT common.load_config), so ${VAR} secret
        # placeholders come through unresolved and real secret values are
        # never sent to the browser.
        raw = read_config_text(state["path"])
        parsed = yaml.safe_load(raw) or {}
        # The passcode hash never goes to the browser (it's managed through the
        # dedicated /api/auth/passcode endpoint, not the config editor).
        if isinstance(parsed.get("webapp"), dict):
            parsed["webapp"].pop("config_passcode_hash", None)
        # The zone auto-detected from the configured location, shown in the UI's
        # timezone field when it's left on auto. Best-effort (cached).
        try:
            import events
            detected_tz = events.detect_timezone(state["cfg"])
        except Exception:
            detected_tz = None
        return jsonify({
            "config": parsed,
            "path": str(state["path"]),
            "accent_colors": list(ACCENT_COLORS),
            "password_vars": available_password_vars(),
            "mqtt_password_vars": available_mqtt_password_vars(),
            "detected_timezone": detected_tz,
            # The ranges for the webapp: settings, so the Config page never
            # hard-codes them (common.WEBAPP_SETTINGS is the one source).
            "webapp_limits": {k: {"default": d, "min": lo, "max": hi}
                              for k, (d, lo, hi) in WEBAPP_SETTINGS.items()},
        })

    @app.post("/api/config")
    @require_config_auth
    def save_config():
        if not state["path"]:
            return jsonify({"error": "no config file path known"}), 400
        new_cfg = request.get_json(force=True, silent=True)
        if not isinstance(new_cfg, dict):
            return jsonify({"error": "request body must be a JSON object"}), 400

        problems = validate_config(new_cfg)
        if problems:
            return jsonify({"error": "validation failed", "problems": problems}), 400

        path = state["path"]
        # get_config strips the passcode hash before sending config to the
        # browser, so the saved payload never carries it — re-inject the
        # current on-disk hash so a config save doesn't silently disable auth.
        try:
            on_disk = yaml.safe_load(read_config_text(path)) or {}
            existing_hash = (on_disk.get("webapp") or {}).get("config_passcode_hash")
            old_root = (on_disk.get("storage") or {}).get("root")
        except (OSError, yaml.YAMLError):
            existing_hash = None
            old_root = None
        if existing_hash and isinstance(new_cfg.get("webapp"), dict):
            new_cfg["webapp"]["config_passcode_hash"] = existing_hash
        elif existing_hash:
            new_cfg.setdefault("webapp", {})["config_passcode_hash"] = existing_hash

        backup = path.with_suffix(path.suffix + ".bak")
        try:
            # copyfile, not copy2: copy2 also chmods/utimes the backup, which the
            # service user can't do on a file the admin owns (config.yaml.bak is
            # admin:reolapse 0660). copyfile just rewrites the contents.
            if path.exists():
                shutil.copyfile(path, backup)
            # Rendered first so a serialisation error can't leave config.yaml
            # truncated; written in place under an exclusive lock (no rename:
            # see common.locked_config_file).
            write_config_text(path, yaml.safe_dump(
                new_cfg, sort_keys=False, default_flow_style=False, allow_unicode=True))
        except OSError as exc:
            return jsonify({"error": f"failed to write {path}: {exc}"}), 500

        note = (
            "Saved. The web app picks the change up in every worker straight "
            "away, but capture.py and build_timelapse.py are separate "
            "processes — restart the reolapse-capture/reolapse-web services "
            "(or `docker compose restart`) for them to pick it up too. "
            f"Previous version backed up to {backup.name}. Comments and "
            "formatting in config.yaml are not preserved by this editor."
        )
        try:
            adopt_saved_config()
            if old_root is not None and new_cfg["storage"].get("root") != old_root:
                note += (" You changed storage.root: on systemd installs, re-run upgrade.sh "
                         "(with the same REOLAPSE_REF you installed with) before capture "
                         "can write to the new location — the service sandbox only allows "
                         "the storage path it was set up with.")
        except SystemExit as exc:
            return jsonify({"ok": True, "note": note,
                            "warning": f"saved, but this page failed to reload it: {exc}"})
        return jsonify({"ok": True, "note": note,
                        "warnings": config_warnings(state["cfg"])})

    @app.post("/api/discover")
    @require_config_auth
    def discover():
        body = request.get_json(silent=True) or {}
        prefix = body.get("subnet") or local_subnet_prefix()
        ips = [f"{prefix}.{i}" for i in range(1, 255)]
        found = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
            for result in pool.map(probe_reolink_ip, ips):
                if result:
                    found.append(result)
        found.sort(key=lambda d: tuple(int(x) for x in d["ip"].split(".")))
        return jsonify({"subnet": prefix, "found": found})

    @app.post("/api/discover/identify")
    @require_config_auth
    def discover_identify():
        body = request.get_json(silent=True) or {}
        host = body.get("host")
        username = body.get("username")
        password = body.get("password")
        if not (host and username and password):
            return jsonify({"error": "host, username, and password are required"}), 400
        result = identify_reolink_device(host, username, password, https=bool(body.get("https", True)))
        if "error" in result:
            return jsonify(result), 502
        return jsonify(result)

    @app.post("/api/restart")
    @require_config_auth
    def restart_services():
        # Read before asking: the page compares this with the value after the
        # reload to say whether capture really restarted.
        before = capture_active_since()
        ok, message = request_restart()
        if not ok:
            return jsonify({"error": message}), 500
        # The web service is restarted too, which would kill this very request
        # if done synchronously — the trigger is written after a short delay so
        # this response reaches the client first. The connection will still
        # drop a moment later; the frontend treats that as expected.
        return jsonify({
            "ok": True,
            "capture_active_since": before,
            "note": f"{message}. The page will disconnect for a few seconds, then reload.",
        })

    @app.get("/api/auth")
    def auth_status():
        # Always open: the frontend calls this to decide whether to show the
        # passcode form. Reveals only whether a gate exists, never the hash.
        body = {"enabled": auth_enabled(), "authed": session_valid()}
        # The restart flow probes with ?capture=1 to learn when capture came
        # back up; ordinary page loads skip the systemctl call.
        if request.args.get("capture"):
            body["capture_active_since"] = capture_active_since()
        return jsonify(body)

    @app.post("/api/auth")
    def auth_login():
        if not auth_enabled():
            return jsonify({"error": "no passcode is set; the Config page is open"}), 400
        # Reserve-then-verify: the attempt is counted (atomically, across all
        # workers) BEFORE the slow passcode check, so a burst of parallel
        # guesses can't all slip past the limit before any of them is recorded.
        try:
            allowed, retry = store.reserve_attempt(
                webapp_setting(state["cfg"], "login_max_failures"),
                webapp_setting(state["cfg"], "login_window_seconds"))
        except StateStoreError as exc:
            return store_unavailable(exc)
        if not allowed:
            return jsonify({"error": f"too many attempts — wait {retry}s and try again",
                            "retry_after": retry}), 429
        body = request.get_json(silent=True) or {}
        if not verify_passcode(str(body.get("passcode") or ""), passcode_hash()):
            time.sleep(0.4)   # blunt scripted guessing; harmless at this scale
            return jsonify({"error": "incorrect passcode"}), 401   # reservation stays
        try:
            store.clear_attempts()
            token = new_session()
        except StateStoreError as exc:
            return store_unavailable(exc)
        return set_session_cookie(jsonify({"ok": True}), token)

    @app.post("/api/auth/logout")
    def auth_logout():
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            try:
                store.delete_session(token)
            except StateStoreError:
                pass   # can't revoke what can't be read; session_valid fails closed anyway
        resp = jsonify({"ok": True})
        resp.delete_cookie(SESSION_COOKIE, samesite="Lax")
        return resp

    @app.post("/api/auth/passcode")
    def set_passcode():
        # Setting the FIRST passcode is open — it matches the currently-open
        # page (same trust model as everything else being unauthenticated).
        # Changing or clearing an existing one requires a valid session.
        if auth_enabled() and not session_valid():
            return jsonify({"error": "authentication required", "auth_required": True}), 401
        if not state["path"]:
            return jsonify({"error": "no config file path known"}), 400

        body = request.get_json(silent=True) or {}
        if body.get("clear"):
            new_hash = ""
        else:
            new_passcode = str(body.get("passcode") or "")
            if len(new_passcode) < MIN_PASSCODE_LEN:
                return jsonify({"error": f"passcode must be at least {MIN_PASSCODE_LEN} characters"}), 400
            new_hash = hash_passcode(new_passcode)

        # Refuse BEFORE touching config.yaml if sessions can't be recorded or
        # cleared: a passcode that is set but whose sessions can't be revoked
        # (or issued) would be worse than no change.
        try:
            store.check()
        except StateStoreError as exc:
            return store_unavailable(exc)

        path = state["path"]
        try:
            parsed = yaml.safe_load(read_config_text(path)) or {}
        except (OSError, yaml.YAMLError) as exc:
            return jsonify({"error": f"failed to read {path}: {exc}"}), 500
        webapp_cfg = parsed.get("webapp")
        if not isinstance(webapp_cfg, dict):
            webapp_cfg = {}
            parsed["webapp"] = webapp_cfg
        if new_hash:
            webapp_cfg["config_passcode_hash"] = new_hash
        else:
            webapp_cfg.pop("config_passcode_hash", None)

        backup = path.with_suffix(path.suffix + ".bak")
        try:
            # copyfile, not copy2: copy2 also chmods/utimes the backup, which the
            # service user can't do on a file the admin owns (config.yaml.bak is
            # admin:reolapse 0660). copyfile just rewrites the contents.
            if path.exists():
                shutil.copyfile(path, backup)
            write_config_text(path, yaml.safe_dump(
                parsed, sort_keys=False, default_flow_style=False, allow_unicode=True))
        except OSError as exc:
            return jsonify({"error": f"failed to write {path}: {exc}"}), 500
        try:
            adopt_saved_config()
        except SystemExit as exc:
            return jsonify({"error": f"saved, but this page failed to reload config: {exc}"}), 500

        # Any passcode change invalidates existing sessions. Setting one from an
        # open page logs the setter straight in; clearing drops the cookie.
        try:
            clear_sessions()
            token = new_session() if new_hash else None
        except StateStoreError:
            # Lost the database between the check above and now. The other
            # workers already see the new passcode, so say what state we're in.
            return jsonify({"error": "the passcode was changed, but the login state "
                                     "database became unavailable, so existing "
                                     "sessions could not be revoked; check the web "
                                     "service log"}), 503
        if new_hash:
            return set_session_cookie(jsonify({"ok": True, "enabled": True}), token)
        resp = jsonify({"ok": True, "enabled": False})
        resp.delete_cookie(SESSION_COOKIE, samesite="Lax")
        return resp

    @app.get("/videos/<camera>/<vtype>/<name>")
    def serve_video(camera, vtype, name):
        path = video_path(state["cfg"], camera, vtype, name)
        if path is None:
            abort(404)
        # send_from_directory handles Range requests, which <video> seeking needs.
        return send_from_directory(path.parent, path.name)

    @app.get("/api/cameras/<camera>/latest.jpg")
    def latest_frame(camera):
        """The camera's newest frame, full resolution. Unauthenticated, like the
        video pages. Only a configured camera name is ever looked up, and the
        resolved file must still sit under the snapshots dir."""
        cfg = state["cfg"]
        known = {str((c or {}).get("name")) for c in cfg.get("cameras") or []}
        if not CAMERA_NAME_RE.match(camera) or camera not in known:
            abort(404)
        found = newest_frame(cfg, camera)
        if found is None:
            abort(404)
        root = snapshots_dir(cfg).resolve()
        path = found.resolve()
        if not path.is_relative_to(root):
            abort(404)
        resp = send_from_directory(path.parent, path.name, mimetype="image/jpeg")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.delete("/api/videos/<camera>/<vtype>/<name>")
    @require_config_auth
    def delete_video(camera, vtype, name):
        cfg = state["cfg"]
        path = video_path(cfg, camera, vtype, name)
        if path is None or not path.is_file():
            return jsonify({"error": "no such video"}), 404
        try:
            path.unlink()
        except OSError as exc:
            return jsonify({"error": f"failed to delete {path.name}: {exc}"}), 500

        result = {"ok": True, "deleted": f"{camera}/{vtype}/{name}"}
        if vtype == "events":
            # events.jsonl indexes clips by path; a deleted clip must leave the
            # index in the same request, not 24h later on the next nightly build.
            try:
                import build_timelapse
                result["index_entries_removed"] = build_timelapse.sync_events_index(cfg)
            except Exception as exc:
                app.logger.exception("events index sync failed after deleting %s", path.name)
                result["warning"] = (
                    f"{path.name} was deleted, but the events index could not be "
                    f"updated ({exc}). It will self-heal on the next nightly build.")
        return jsonify(result)

    return app


def wsgi():
    """Gunicorn app factory (webapp/gunicorn.conf.py: wsgi_app = "webapp.app:wsgi()").

    Runs once per worker (preload_app is off), so every worker builds its own
    app from the file and later follows it via the reload hook.
    """
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config_path = Path(os.environ.get("REOLAPSE_CONFIG") or DEFAULT_CONFIG).resolve()
    cfg = load_config(str(config_path))
    # Same as main(): keep serving when storage isn't writable so the Config
    # page can fix it.
    check_storage_writable(cfg["storage"]["root"], log)
    log.info("ReoLapse web v%s worker %s", APP_VERSION, os.getpid())
    return create_app(cfg, config_path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None, help="path to config.yaml")
    args = parser.parse_args()

    # Same setup as capture/scheduler/build. Without it Python's fallback only
    # prints WARNING and up, so every INFO line here (build starts, restarts)
    # was silently dropped.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config_path = Path(args.config).resolve() if args.config else DEFAULT_CONFIG
    cfg = load_config(str(config_path))
    # Unlike capture, keep running when storage isn't writable: the Config page
    # is how the user fixes storage.root, so it has to stay reachable.
    check_storage_writable(cfg["storage"]["root"], log)
    web = cfg.get("webapp", {})
    print(f"ReoLapse web v{APP_VERSION}")
    log.info("Starting the Flask development server (single process). Production "
             "runs under Gunicorn: gunicorn -c webapp/gunicorn.conf.py")
    app = create_app(cfg, config_path)
    app.run(host=web.get("host", "127.0.0.1"), port=web.get("port", 8080), threaded=True)


if __name__ == "__main__":
    main()
