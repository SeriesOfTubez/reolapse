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
import math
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
import common  # noqa: E402
import control  # noqa: E402
import whats_new  # noqa: E402
from update_check import check_for_update  # noqa: E402
from common import (APP_ROOT, APP_VERSION, BUILD_HISTORY_ENCODERS, BUILD_REASONS,  # noqa: E402
                    VIDEO_DELETED_MARKER, BuildQueueFull, build_request_summaries, queue_build,
                    BUILD_LOCK_WAIT_MINUTES, build_history_days, camera_daylight_config,
                    WEBAPP_SETTINGS, config_path_or_default, config_write_problem,
                    config_write_error_text, default_config_path, config_signature, build_lock_wait_minutes_valid,
                    camera_events_enabled, camera_interval_seconds, check_storage_writable, clear_sprite_redo_request,
                    load_config, read_capture_config, read_sprite_redo_request,
                    write_sprite_redo_request,
                    local_today, mp4_duration_seconds, newest_frame, read_build_history,
                    read_build_status, remove_video_files, sidecar_path, sidecar_suffix,
                    read_config_text, snapshots_dir, tzinfo_for, videos_dir,
                    webapp_autoplay, webapp_setting, webapp_setting_valid, write_config_text)
from config_validation import (ACCENT_COLORS, CAMERA_NAME_RE, ENV_VAR_RE,  # noqa: E402,F401
                               LEGACY_ACCENTS, MAX_FORECAST_DAYS, MIN_INTERVAL_SECONDS,
                               MQTT_SLUG_RE, REQUIRED_SECTIONS, validate_config,
                               validate_mqtt)
from webapp.state_store import StateStore, StateStoreError, state_db_path  # noqa: E402

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

log = logging.getLogger("reolapse.web")

VIDEO_TYPES = ("daily", "yearly", "events")
US_ZIP_RE = re.compile(r"^\d{5}$")
# Convention (not enforced by ENV_VAR_RE, which accepts any valid env var
# name): password vars are discoverable in the Config page's dropdown when
# they're named REOLINK_PASSWORD or REOLINK_PASSWORD_<anything>.
PASSWORD_VAR_RE = re.compile(r"^REOLINK_PASSWORD(_\w+)?$")
MQTT_PASSWORD_VAR_RE = re.compile(r"^MQTT_PASSWORD(_\w+)?$")
DEFAULT_ACCENT = "indigo"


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


def media_path(cfg, camera, vtype, name):
    """Resolved path for anything served under /videos/: a video, or one of its
    sidecars (poster, hover sprite, frame clock). A sidecar is served only
    beside a video that exists, and only after the same checks as the video
    itself, applied to the mp4 it belongs to; no other suffix is ever served."""
    if name.endswith(".mp4"):
        return video_path(cfg, camera, vtype, name)
    suffix = sidecar_suffix(name)
    if suffix is None or name != Path(name).name:
        return None
    video = video_path(cfg, camera, vtype, name[:-len(suffix)] + ".mp4")
    if video is None or not video.is_file():
        return None
    side = sidecar_path(video, suffix)
    return side if side.is_file() and not side.is_symlink() else None


VIDEO_PAGE_SIZES = (24, 48, 96)
DEFAULT_VIDEO_PAGE_SIZE = 48
WHEN_RE = re.compile(r"^(?:\d{4}(?:-\d{2})?)$")
PAGED_VIDEO_ARGS = ("type", "camera", "tag", "when", "page", "per")


def _video_date(vtype, label):
    """The calendar day a video belongs to, for ordering and the month facet. A
    yearly video has no day: it sorts as the last day of its year."""
    if vtype == "yearly":
        return f"{label}-12-31"
    return label[:10]


def _event_tag(label):
    """'2026-11-02_storm-2' -> 'storm'."""
    rest = label[11:] if len(label) > 11 else ""
    return re.sub(r"-\d+$", "", rest) or None


def scan_videos(cfg, camera=None):
    """Every finished video as a light dict (no header reads)."""
    root = videos_dir(cfg)
    found = []
    if not root.exists():
        return found
    for cam_dir in sorted(root.iterdir()):
        if not cam_dir.is_dir() or (camera and cam_dir.name != camera):
            continue
        for vtype in VIDEO_TYPES:
            type_dir = cam_dir / vtype
            if not type_dir.is_dir():
                continue
            for f in type_dir.glob("*.mp4"):
                found.append({"camera": cam_dir.name, "type": vtype, "label": f.stem,
                              "path": f, "date": _video_date(vtype, f.stem)})
    return found


def read_events_index(cfg):
    """events.jsonl by clip path ('cam/events/name.mp4'); unreadable lines skipped."""
    out = {}
    try:
        text = (cfg["storage"]["root"] / "events.jsonl").read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        try:
            entry = json.loads(line)
            out[str(entry["video"])] = entry
        except (ValueError, KeyError, TypeError):
            continue
    return out


def archived_days(cfg, camera, year):
    """Distinct days that have an archived frame for one camera and year (the
    yearly card's "340 of 365 days"). 0 for anything unreadable."""
    if not CAMERA_NAME_RE.match(camera) or not re.fullmatch(r"\d{4}", year):
        return 0
    folder = cfg["storage"]["root"] / "yearly_frames" / camera / year
    try:
        return len({e.name[:5] for e in os.scandir(folder) if e.name.endswith(".jpg")})
    except OSError:
        return 0


def spans_by_day(events_index):
    """events.jsonl spans grouped by (camera, date), sorted by start: built once
    per request so describing N videos is not N passes over every event."""
    out = {}
    for e in events_index.values():
        out.setdefault((e.get("camera"), e.get("date")), []).append(
            {k: e.get(k) for k in ("tag", "start", "end")})
    for spans in out.values():
        spans.sort(key=lambda s: str(s.get("start")))
    return out


def describe_video(v, events_index, cfg=None, spans=None):
    f = v["path"]
    stat = f.stat()
    base = f"/videos/{v['camera']}/{v['type']}/"
    item = {
        "camera": v["camera"],
        "type": v["type"],
        "label": v["label"],
        "date": v["date"],
        "url": f"{base}{f.name}",
        "size_mb": round(stat.st_size / 1e6, 1),
        # Read from the MP4 header; None for a file that is not (yet) a
        # complete MP4.
        "duration_s": mp4_duration_seconds(f),
        "built_at": dt.datetime.fromtimestamp(stat.st_mtime)
                      .astimezone().isoformat(timespec="seconds"),
    }
    # Sidecars (RL-19): a URL only when the file exists, so the UI never asks
    # for a poster that is not there.
    for key, suffix in (("poster", ".jpg"), ("sprite", ".sprite.jpg"),
                        ("frames", ".frames.json")):
        if sidecar_path(f, suffix).is_file():
            item[key] = f"{base}{f.stem}{suffix}"
    if v["type"] == "events":
        item["tag"] = _event_tag(v["label"])
        entry = events_index.get(f"{v['camera']}/events/{f.name}")
        if entry:
            item["event"] = {k: entry.get(k) for k in ("tag", "start", "end", "frames")}
            item["tag"] = entry.get("tag") or item["tag"]
    if v["type"] in ("daily", "events"):
        # Every recorded span for this camera and day: the player draws them on
        # its timeline (clamped to what the video holds).
        if spans is None:
            spans = spans_by_day(events_index)
        day_spans = spans.get((v["camera"], v["date"]))
        if day_spans:
            item["spans"] = [dict(s) for s in day_spans]
    if v["type"] == "yearly" and cfg is not None:
        item["days_archived"] = archived_days(cfg, v["camera"], v["label"])
    return item


def failed_build_cards(cfg, videos, kinds_wanted, camera, tag, when):
    """Failed builds with no video to show for them (RL-25 / G9), one card per
    camera that lacks the video. Built from build_history.jsonl, so only as far
    back as that file goes. Reasons are the fixed phrases the history already
    holds; no exception text exists here to leak."""
    if tag:
        return []
    have = {(v["camera"], v["type"], v["label"]) for v in videos}
    have_event_days = {(v["camera"], v["label"][:10]) for v in videos if v["type"] == "events"}
    cams = [str((c or {}).get("name")) for c in cfg.get("cameras") or []]
    seen, cards = set(), []
    try:
        history = read_build_history(cfg, build_history_days(cfg))
    except Exception:
        log.exception("build history unreadable (failed-build cards skipped)")
        return []
    for entry in history:      # newest first
        if entry.get("ok"):
            continue
        kind, label = entry.get("kind"), str(entry.get("label") or "")
        vtype = {"daily": "daily", "yearly": "yearly", "event": "events"}.get(kind)
        if vtype is None or (kinds_wanted and vtype not in kinds_wanted):
            continue
        day = _video_date(vtype, label)
        if not re.match(r"^\d{4}(-\d{2}-\d{2})?$", label):
            continue
        for cam in entry.get("cameras") or cams:
            if camera and cam != camera:
                continue
            key = (cam, vtype, label)
            if key in seen:
                continue
            seen.add(key)
            if vtype == "events":
                if (cam, label) in have_event_days:
                    continue
            elif key in have:
                continue
            if when != "newest" and (not day.startswith(when)
                                     or (len(when) == 7 and vtype == "yearly")):
                continue
            cards.append({"camera": cam, "type": vtype, "label": label, "date": day,
                          "kind": "daily" if vtype == "events" else kind,
                          "reason": entry.get("reason") or "",
                          "finished_at": entry.get("finished_at")})
    return cards


BUILD_NIGHTS = 7                 # rows in Home's "Build nights" panel
NIGHT_RETRY_HOURS = 6            # how long after a night's build its retries still belong to it
_FAILED_PHRASES = set(BUILD_REASONS.values())


def _iso_day(value):
    try:
        return dt.date.fromisoformat(str(value)).isoformat()
    except ValueError:
        return None


def _read_build_times(cfg):
    """build_times.jsonl lines, oldest first; unreadable lines are skipped."""
    try:
        text = (cfg["storage"]["root"] / "build_times.jsonl").read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (isinstance(entry, dict) and _iso_day(entry.get("date"))
                and isinstance(entry.get("seconds"), (int, float))
                and not isinstance(entry.get("seconds"), bool)
                and math.isfinite(entry["seconds"]) and entry["seconds"] >= 0):
            out.append(entry)
    return out


def _night_encoder(line):
    """The one encoder name a night's history line records (RL-45): "h264_vaapi",
    "libx264", "mixed" when its cameras differ, None when it records none (a
    night from before 0.8.0). Only names the history writer can produce."""
    found = set()
    encoders = line.get("encoders") if isinstance(line, dict) else None
    if isinstance(encoders, dict):
        found = {v for v in encoders.values() if v in BUILD_HISTORY_ENCODERS}
    if not found:
        return None
    return found.pop() if len(found) == 1 else "mixed"


def build_nights(cfg, history, limit=BUILD_NIGHTS):
    """One entry per nightly daily build, newest date first (RL-36).

    Durations come from build_times.jsonl (every run that reached its `finally`,
    camera failures included), the outcome from that night's own non-retry daily
    line in `history` (it only exists from 0.7.0, so older nights have ok=None).
    A night's own line is the earliest one for its date: a later hand-made
    rebuild of the same day does not rewrite how the night went. Retry lines
    (marked "retry") finish inside the nightly maintenance after the build and
    are listed under the night they ran in. Reasons are BUILD_REASONS phrases
    only, whatever the files hold."""
    own, retries = {}, []
    for e in sorted(history, key=lambda e: str(e.get("finished_at"))):    # oldest first
        if e.get("kind") != "daily":
            continue
        label = _iso_day(e.get("label"))
        if label is None:
            continue
        if e.get("retry"):
            retries.append((e, label))
        else:
            own.setdefault(label, e)
    times = {}
    for t in _read_build_times(cfg):
        times.setdefault(_iso_day(t["date"]), t)
    nights = []
    for date in sorted(set(own) | set(times), reverse=True)[:limit]:
        t, line = times.get(date), own.get(date)
        start = end = None
        try:
            if t:
                run_at = dt.datetime.strptime(str(t.get("run_at")), "%Y-%m-%d %H:%M:%S")
                start = run_at - dt.timedelta(seconds=t["seconds"])
                end = run_at + dt.timedelta(hours=NIGHT_RETRY_HOURS)
        except ValueError:
            start = None
        if start is None:                       # no usable run time: the calendar day after
            start = dt.datetime.combine(dt.date.fromisoformat(date) + dt.timedelta(days=1), dt.time())
            end = start + dt.timedelta(days=1)
        merged = {}
        for e, label in retries:
            try:
                when = dt.datetime.strptime(str(e.get("finished_at")), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if start <= when <= end:
                merged[label] = merged.get(label, True) and bool(e.get("ok"))
        ok = None if line is None else bool(line.get("ok"))
        reason = ""
        if ok is False:
            reason = line.get("reason")
            if reason not in _FAILED_PHRASES:
                reason = BUILD_REASONS["failed"]
        nights.append({"date": date,
                       "seconds": round(float(t["seconds"]), 1) if t else None,
                       "ok": ok, "reason": reason,
                       "encoder": _night_encoder(line),
                       "retries": [{"label": k, "ok": v} for k, v in sorted(merged.items())]})
    return nights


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
        # Never str(exc): a requests error's text carries the request URL, whose
        # query string holds user= and password=. The class name only (host is
        # request input: logging it would open a log-injection path).
        log.warning("identifying a device failed: %s", type(exc).__name__)
        return {"error": "could not identify the device; see the web service log"}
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


# One implementation, shared with capture.py (RL-26). Kept under this name so
# the web app's call sites (and the tests that wrap it) are unchanged.
_config_signature = config_signature


def _with_live_disk(cfg, data):
    """/api/storage's payload with the disk numbers read now (RL-56).

    storage_stats.json is only rewritten by a build, so on a full disk it keeps
    saying what the last build saw. The three disk fields are overlaid with a
    live statvfs; the forecast is redone with the live free space when the file
    holds what it needs (system.history_days, written by compute_stats), else
    the stored forecast stays. Any failure here is logged and the file is
    served as it was: the overlay must never turn into a 500."""
    if not isinstance(data, dict):
        return data
    try:
        import storage_stats
        system = dict(data.get("system") or {})
        system.update(storage_stats.live_disk(cfg))
        system["disk_live"] = True
        # The two thresholds the header banner needs on every page (Home gets them
        # from /api/availability); bounded whole numbers, nothing sensitive.
        out = dict(data, system=system, attention={
            "disk_full_mb": webapp_setting(cfg, "attention_disk_full_mb"),
            "heavy_day_pct": webapp_setting(cfg, "attention_heavy_day_pct")})
    except Exception:
        log.exception("live disk overlay failed; serving the stats file as written")
        return data
    try:
        if "history_days" in system and "forecast" in system:
            system["forecast"] = storage_stats._forecast(cfg, system, system["history_days"])
    except Exception:
        log.exception("forecast refresh failed; keeping the stored forecast")
    return out


# Settings bound when a process starts, so a save can't apply them live
# (RL-26): capture keeps the storage root it was sandboxed with, and Gunicorn
# binds host/port/workers/threads at start. Everything else applies by itself.
RESTART_ONLY = (("storage", "root"), ("webapp", "host"), ("webapp", "port"),
                ("webapp", "workers"), ("webapp", "threads"))


def restart_needed(old_cfg, new_cfg):
    """Restart-only settings that differ between two raw configs, as dotted names."""
    return [f"{sec}.{key}" for sec, key in RESTART_ONLY
            if (old_cfg.get(sec) or {}).get(key) != (new_cfg.get(sec) or {}).get(key)]


# gunicorn.conf.py (the master) puts the raw webapp host/port/workers/threads it
# bound with here as JSON; workers inherit it, so a worker respawned after a
# save still knows what the running server was started with.
RUNNING_WEB_ENV = "REOLAPSE_RUNNING_WEB"


def running_baseline(raw_at_start, environ=None):
    """The restart-only settings the running services started with, config-shaped,
    so restart_needed(baseline, new) names a restart until one really happens,
    not only on the save that made the change. Web bind settings come from the
    Gunicorn master (RUNNING_WEB_ENV) when present, else from the file as this
    process first read it (dev server); storage.root from the file at start
    (capture and web start together). None when nothing is known."""
    environ = os.environ if environ is None else environ
    raw = raw_at_start if isinstance(raw_at_start, dict) else None
    web = None
    try:
        parsed = json.loads(environ.get(RUNNING_WEB_ENV) or "null")
        if isinstance(parsed, dict):
            web = parsed
    except ValueError:
        web = None
    if web is None and raw is not None:
        web = {k: (raw.get("webapp") or {}).get(k) for sec, k in RESTART_ONLY if sec == "webapp"}
    if web is None and raw is None:
        return None
    root = (raw.get("storage") or {}).get("root") if raw is not None else None
    return {"storage": {"root": root}, "webapp": dict(web or {})}


def signature_key(sig):
    """A config signature as a string: mtime_ns is past JavaScript's safe
    integer range, so the browser compares these, not the numbers."""
    return ":".join(str(v) for v in sig) if sig else None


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


# --- Latest-frame thumbnails (RL-24) ------------------------------------------
# Only the width the Home cards use. The route is public, and every distinct
# width means a new ffmpeg run, so an open range would let anyone keep the
# server re-encoding by alternating values.
THUMB_WIDTHS = (480,)
THUMB_TIMEOUT_SECONDS = 20
_THUMB_LOCKS = {}
_THUMB_LOCKS_GUARD = threading.Lock()


def _thumb_lock(camera):
    with _THUMB_LOCKS_GUARD:
        return _THUMB_LOCKS.setdefault(camera, threading.Lock())


def make_thumbnail(cfg, camera, source, width):
    """The camera's newest frame as a `width`-px JPEG under
    <storage root>/thumbs/latest/<camera>.jpg, made once per new frame: the key
    (width, frame name, mtime) sits beside it, and a request that finds the same
    key serves the file as it is. Returns the thumbnail's path, or None when
    ffmpeg is missing or fails (the caller then serves the full-size frame).
    Written to a temp file and renamed, so two workers never leave half a JPEG."""
    out_dir = Path(cfg["storage"]["root"]) / "thumbs" / "latest"
    thumb = out_dir / f"{camera}.jpg"
    key_file = out_dir / f"{camera}.key"
    try:
        stat = source.stat()
    except OSError:
        return None
    key = f"{width}|{source.parent.name}/{source.name}|{stat.st_mtime_ns}"

    def fresh():
        try:
            return thumb.is_file() and key_file.read_text(encoding="utf-8") == key
        except OSError:
            return False

    if fresh():
        return thumb
    with _thumb_lock(camera):
        if fresh():                      # another thread made it while this one waited
            return thumb
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            log.warning("ffmpeg not found; serving the full-size frame for %s", camera)
            return None
        tmp = out_dir / f"{camera}.{os.getpid()}.{threading.get_ident()}.tmp.jpg"
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [ffmpeg, "-v", "error", "-y", "-i", str(source),
                 "-vf", f"scale='min({width},iw)':-2", "-frames:v", "1", "-q:v", "4", str(tmp)],
                check=True, capture_output=True, timeout=THUMB_TIMEOUT_SECONDS)
            if not tmp.is_file() or tmp.stat().st_size == 0:
                raise OSError("ffmpeg wrote no thumbnail")
            os.replace(tmp, thumb)
            key_tmp = out_dir / f"{camera}.key.{os.getpid()}.{threading.get_ident()}.tmp"
            key_tmp.write_text(key, encoding="utf-8")
            os.replace(key_tmp, key_file)
        except (subprocess.SubprocessError, OSError) as exc:
            log.warning("thumbnail for %s failed (%s); serving the full-size frame",
                        camera, getattr(exc, "stderr", None) or exc)
            return None
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    return thumb


def build_schedule_view(cfg):
    """What the Home page's "Coming up" footer says about builds: when the
    scheduled daily build runs (the shipped schedule: the same 00:10 in the
    systemd timer and in scheduler.py), how many cameras are night-mode (their
    build runs when the night ends, not at that time) and whether event clips
    are on. Nothing secret."""
    from scheduler import DAILY_AT
    cams = [c for c in cfg.get("cameras") or [] if isinstance(c, dict) and c.get("name")]
    night = 0
    for cam in cams:
        dl = camera_daylight_config(cfg, cam)
        if dl.get("enabled") and str(dl.get("mode") or "day").strip().lower() == "night":
            night += 1
    import events
    return {"daily_build_at": DAILY_AT.strftime("%H:%M"), "cameras": len(cams),
            "night_cameras": night, "event_clips": bool(events.effective_tags(cfg, "video_tags"))}


def create_app(cfg, config_path=None):
    app = Flask(__name__, static_folder="static")
    # Mutable so a config change can update what every route sees without
    # restarting this process. "sig" is the on-disk signature of the config
    # currently loaded; "bad_sig" the last one that failed to load. capture.py/
    # build_timelapse.py are separate processes and still need a restart.
    path = Path(config_path) if config_path else None
    state = {"cfg": cfg, "path": path,
             "sig": _config_signature(path) if path else None, "bad_sig": None}
    # What the running processes were started with, for the save's restart cue.
    try:
        raw_at_start = yaml.safe_load(read_config_text(path)) if path else None
    except (OSError, yaml.YAMLError):
        raw_at_start = None
    state["running"] = running_baseline(raw_at_start)
    reload_lock = threading.Lock()

    # Sessions and the failed-login window live in SQLite so every Gunicorn
    # worker sees the same ones (see state_store.py). The file location is
    # fixed from the STARTUP config: changing storage.root on the Config page
    # doesn't move it until the web service restarts. Nothing touches the file
    # while no passcode is set.
    store = StateStore(state_db_path(cfg))

    # RL-59: note the running version (once per worker; idempotent, best-effort)
    # so /api/whats-new knows whether this start followed an upgrade. Like the
    # state database above it follows the STARTUP storage root.
    whats_new.record_version(cfg["storage"]["root"], APP_VERSION)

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
        return jsonify({"error": "the login state database is unavailable "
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
        try:
            return list_videos_inner()
        except Exception:
            # Public route: the cause goes to the log, never into the response.
            log.exception("video list failed")
            return jsonify({"error": "video list unavailable, see the web service log"}), 500

    def list_videos_inner():
        cfg = state["cfg"]
        if any(a in request.args for a in PAGED_VIDEO_ARGS):
            return list_videos_paged(cfg)
        # Without query parameters: the whole list, as before (Home and the MQTT
        # callers use it). Poster/sprite/frames URLs ride along when they exist.
        index = read_events_index(cfg)
        spans = spans_by_day(index)
        videos = [describe_video(v, index, cfg, spans) for v in scan_videos(cfg)]
        videos.sort(key=lambda v: (v["camera"], v["type"], v["label"]), reverse=True)
        return jsonify({
            "cameras": sorted({v["camera"] for v in videos}),
            "videos": videos,
            "warnings": config_warnings(cfg),
            "version": APP_VERSION,
            # Public (the video pages have no login); a plain boolean.
            "autoplay": webapp_autoplay(cfg),
        })

    def list_videos_paged(cfg):
        """The Videos gallery's query (RL-25): filter, order newest first, page.
        `facets` feed the selects: months/years/tags count what matches the OTHER
        filters, so choosing a month never empties its own list."""
        args = request.args
        vtype = (args.get("type") or "all").strip()
        if vtype not in ("all",) + VIDEO_TYPES:
            return jsonify({"error": "type must be all, daily, yearly or events"}), 400
        camera = (args.get("camera") or "").strip() or None
        tag = (args.get("tag") or "").strip() or None
        when = (args.get("when") or "newest").strip()
        if when != "newest" and not WHEN_RE.match(when):
            when = "newest"
        try:
            per = int(args.get("per", DEFAULT_VIDEO_PAGE_SIZE))
        except (TypeError, ValueError):
            per = DEFAULT_VIDEO_PAGE_SIZE
        if per not in VIDEO_PAGE_SIZES:
            per = DEFAULT_VIDEO_PAGE_SIZE
        try:
            page = max(1, int(args.get("page", 1)))
        except (TypeError, ValueError):
            page = 1

        everything = scan_videos(cfg)
        index = read_events_index(cfg)
        spans = spans_by_day(index)
        for v in everything:
            v["tag"] = _event_tag(v["label"]) if v["type"] == "events" else None

        def wanted(v, ignore_when=False, ignore_tag=False, ignore_type=False,
                   ignore_camera=False):
            if not ignore_type and vtype != "all" and v["type"] != vtype:
                return False
            if not ignore_camera and camera and v["camera"] != camera:
                return False
            if not ignore_tag and tag and v["tag"] != tag:
                return False
            if not ignore_when and when != "newest":
                if len(when) == 4:
                    if not v["date"].startswith(when):
                        return False
                elif v["type"] == "yearly" or not v["date"].startswith(when):
                    return False
            return True

        matched = [v for v in everything if wanted(v)]
        # With every type selected the yearly videos are their own strip above
        # the months (page 1), not part of the paging: one card per camera for
        # the newest year only ("2026 so far"). Past years are under Yearly.
        yearly = []
        if vtype == "all":
            yearly = [v for v in matched if v["type"] == "yearly"]
            newest_year = max((v["label"] for v in yearly), default=None)
            yearly = sorted((v for v in yearly if v["label"] == newest_year),
                            key=lambda v: v["camera"])
            matched = [v for v in matched if v["type"] != "yearly"]
        matched.sort(key=lambda v: (v["date"], v["camera"], v["type"], v["label"]), reverse=True)
        total = len(matched)
        pages = max(1, -(-total // per))
        page = min(page, pages)
        window = matched[(page - 1) * per: page * per]

        facet_base = [v for v in everything if wanted(v, ignore_when=True)]
        months, years = {}, {}
        for v in facet_base:
            years[v["date"][:4]] = years.get(v["date"][:4], 0) + 1
            if v["type"] != "yearly":
                months[v["date"][:7]] = months.get(v["date"][:7], 0) + 1
        tags = sorted({v["tag"] for v in everything
                       if v["tag"] and wanted(v, ignore_tag=True, ignore_when=True)})
        failed = failed_build_cards(
            cfg, everything, None if vtype == "all" else {vtype}, camera, tag, when)
        # A failed card belongs in its month; only the months on this page are
        # drawn, so keep the ones inside the page's date range (open-ended on
        # the first and last page).
        if window:
            hi, lo = window[0]["date"], window[-1]["date"]
            failed = [c for c in failed
                      if (page == 1 or c["date"] <= hi) and (page == pages or c["date"] >= lo)]
        elif page != 1:
            failed = []
        return jsonify({
            "items": [describe_video(v, index, cfg, spans) for v in window],
            "yearly": [describe_video(v, index, cfg, spans) for v in yearly],
            "failed": failed,
            "total": total, "page": page, "pages": pages, "per": per,
            "facets": {
                "months": [{"ym": k, "count": months[k]} for k in sorted(months, reverse=True)],
                "years": [{"year": k, "count": years[k]} for k in sorted(years, reverse=True)],
                "cameras": sorted({v["camera"] for v in everything}),
                "tags": tags,
            },
            "version": APP_VERSION,
        })

    @app.get("/api/build-status")
    def build_status():
        # Polled by the UI to show a "building videos…" indicator. Cheap: reads
        # one small JSON file the build process writes.
        status = dict(read_build_status(state["cfg"]))
        try:
            # Builds waiting for the build runner (RL-45): the UI shows "Queued".
            status["queued"] = build_request_summaries(state["cfg"])
        except Exception:
            log.exception("could not read the build queue")
            status["queued"] = []
        return jsonify(status)

    @app.get("/api/builds")
    def builds():
        """Finished builds from build_history.jsonl for the Home page: the lines
        (newest first) and their totals. `recorded` is whether the history has
        ever held a line, so "nothing in 7 days" and "never recorded" read
        differently. Reasons are fixed phrases, never exception text."""
        try:
            days = max(1, min(build_history_days(state["cfg"]), int(request.args.get("days", 7))))
        except (TypeError, ValueError):
            days = 7
        try:
            everything = read_build_history(state["cfg"])
            recent = read_build_history(state["cfg"], days)
        except Exception:
            log.exception("build history unreadable")
            return jsonify({"error": "build history unavailable", "builds": []}), 503
        ok = [b for b in recent if b.get("ok")]
        seconds = [b["seconds"] for b in ok if isinstance(b.get("seconds"), (int, float))]
        return jsonify({
            "days": days,
            "builds": recent,
            "built": len(ok),
            "failed": len(recent) - len(ok),
            "avg_seconds": round(sum(seconds) / len(seconds), 1) if seconds else None,
            "recorded": bool(everything),
            "nights": build_nights(state["cfg"], everything),
        })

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
            try:
                payload["schedule"] = build_schedule_view(cfg)
            except Exception:
                log.exception("build schedule summary failed")
                payload["schedule"] = None      # the footer just omits it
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

    @app.get("/api/whats-new")
    def whats_new_route():
        # Public and read-only: the changelog is public repo content. Fixed keys
        # only; a failure answers "nothing to show", never a path or exception.
        cfg = state["cfg"]
        try:
            return jsonify(whats_new.whats_new_payload(
                whats_new.read_state(cfg["storage"]["root"]), APP_VERSION,
                webapp_setting(cfg, "whats_new_days"), APP_ROOT))
        except Exception:
            log.exception("what's new failed")
            return jsonify({"show": False, "version": APP_VERSION, "previous": None,
                            "upgraded_at": None, "sections": [], "changelog_url": None})

    @app.get("/api/storage")
    def storage():
        cfg = state["cfg"]
        stats_path = cfg["storage"]["root"] / "storage_stats.json"
        if stats_path.exists():
            data = json.loads(stats_path.read_text(encoding="utf-8"))
        else:
            data = {"generated_at": None, "cameras": {}, "system": {}}
        return jsonify(_with_live_disk(cfg, data))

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
        except Exception:
            log.exception("manual storage stats refresh failed")
            return jsonify({"error": "could not refresh storage stats, see the web service log"}), 500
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
            report = availability.report(cfg, days=days, tz=resolved_tz())
            if isinstance(report, dict):
                # Home's "Needs attention" thresholds (RL-28): bounded whole
                # numbers, nothing sensitive, picked up by an open Home on its
                # next 60 s poll.
                report["attention"] = {
                    "offline_intervals": webapp_setting(cfg, "attention_offline_intervals"),
                    "gap_minutes": webapp_setting(cfg, "attention_gap_minutes"),
                    "disk_pct": webapp_setting(cfg, "attention_disk_pct"),
                    "disk_warn_pct": webapp_setting(cfg, "attention_disk_warn_pct"),
                    "disk_full_mb": webapp_setting(cfg, "attention_disk_full_mb"),
                    "heavy_day_pct": webapp_setting(cfg, "attention_heavy_day_pct"),
                }
            return jsonify(report)
        except Exception:
            # No login on this route: the cause goes to the log, not the page.
            log.exception("availability report failed")
            return jsonify({"error": "availability unavailable, see the web service log",
                            "days": []}), 500

    @app.post("/api/build")
    @require_config_auth
    def start_build():
        """Queue a daily build for one date, a yearly build for one year, or a
        hover-preview redo (RL-45).

        This process does not run the build: it writes a request file into
        <storage root>/build_requests/ and a build runner picks it up
        (reolapse-build.service natively, the scheduler in Docker). The runner
        is the only process that holds the GPU, so the LAN-facing web service
        never needs a render node. The request carries only validated values;
        the runner validates them again before it builds an argv.

        Progress is reported through build_status.json like any other build; until
        the runner starts, /api/build-status lists the request as `queued`.
        """
        payload = request.get_json(silent=True) or {}
        kind = str(payload.get("kind") or "daily").strip()
        camera = (str(payload.get("camera") or "")).strip() or None
        cfg = state["cfg"]
        today = local_today(resolved_tz())
        fields = {"kind": kind, "camera": camera}

        if kind == "daily":
            try:
                date = dt.date.fromisoformat(str(payload.get("date") or "").strip())
            except ValueError:
                return jsonify({"error": "date must be YYYY-MM-DD"}), 400
            if date > today:
                return jsonify({"error": "that date is in the future"}), 400
            label = date.isoformat()
            fields["date"] = label
        elif kind == "yearly":
            try:
                year = int(payload.get("year"))
            except (TypeError, ValueError):
                return jsonify({"error": "year must be a number"}), 400
            if not 2000 <= year <= today.year:
                return jsonify({"error": "year out of range"}), 400
            label = str(year)
            fields["year"] = year
        elif kind == "thumbs":
            # Not a video build: remakes the hover previews (sprites) of every
            # existing video with the current storage.sprite_detail.
            if payload.get("redo") is not True:
                return jsonify({"error": "thumbs builds need redo: true"}), 400
            label = "previews"
            fields["redo"] = True
        else:
            return jsonify({"error": "kind must be daily, yearly or thumbs"}), 400
        names = [c["name"] for c in cfg.get("cameras") or []]
        if camera and camera not in names:
            return jsonify({"error": f"unknown camera: {camera}"}), 400

        # One build at a time: two concurrent encodes on a small host is how
        # you turn a slow build into a swapping one, and they would fight over
        # the same output paths. (The runner still takes the build lock for the
        # real serialisation; this only answers the person clicking.)
        status = read_build_status(cfg)
        if status.get("state") == "running":
            return jsonify({"error": "a build is already running",
                            "status": status}), 409

        try:
            queued, created = queue_build(cfg, source="web", **fields)
        except BuildQueueFull:
            return jsonify({"error": "too many builds are already queued"}), 409
        except Exception:
            log.exception("failed to queue %s build for %s", kind, label)
            return jsonify({"error": "could not queue the build, see the web service log"}), 500
        if created:
            log.info("manual %s build queued for %s (%s)", kind, label, camera or "all cameras")
        return jsonify({"queued": True, "already_queued": not created, "kind": kind, "label": label,
                        "date": label if kind == "daily" else None,
                        "camera": camera,
                        "requested_at": queued.get("requested_at")}), (202 if created else 200)

    # ---- Manual events and camera pause (RL-42) --------------------------
    # The web app only writes <storage.root>/control.json (via control.update);
    # capture notices it within a few seconds. Reads are open like the other
    # status routes; every write needs the Config passcode, same as /api/build.
    # Responses carry fixed phrases, never exception text.

    CONTROL_ERRORS = {
        "bad_minutes": (400, "minutes must be a whole number above zero"),
        "bad_cameras": (400, "cameras must be \"all\" or a list of camera names"),
        "unknown_camera": (400, "unknown camera"),
        "no_eligible_camera": (400, "no camera that takes part in events matched"),
        "too_many_active": (409, "too many on-demand events are already running"),
        "bad_tag": (400, "unknown event tag"),
        "event_active": (409, "that camera is already in an event"),
    }

    def control_error(code, busy=None):
        status, text = CONTROL_ERRORS.get(code, (400, "request refused"))
        extra = {}
        if code == "event_active" and busy:
            # Camera names are configured values; the labels come from a fixed list.
            text = "; ".join(f"{cam} is already in {'an' if label[0] in 'aeiou' else 'a'} "
                             f"{label} event" for cam, label in sorted(busy.items()))
            extra["busy"] = busy
        return jsonify({"error": text, "code": code, **extra}), status

    def control_unavailable(what):
        log.exception("control change failed: %s", what)
        return jsonify({"error": "could not save the change, see the web service log"}), 500

    @app.get("/api/control")
    def control_state():
        cfg = state["cfg"]
        now = int(time.time())
        try:
            current = control.read(cfg, now)
            seen = read_capture_config(cfg) is not None
        except Exception:
            log.exception("control state failed")
            return jsonify({"error": "control state unavailable, see the web service log",
                            "events": [], "paused": {}}), 500
        hint = max([camera_interval_seconds(cfg, c) for c in cfg.get("cameras") or []] or [60])
        conf = control.settings(cfg)
        all_names = control.camera_names(cfg)
        events_out = []
        for e in current["events"]:
            events_out.append({
                "id": e["id"], "tag": e["tag"], "cameras": e["cameras"], "started": e["started"],
                "expires": e["expires"], "source": e["source"], "reason": e["reason"],
                "applied": e["applied"],
                "state": control.event_state(e, now, hint, seen),
            })
        return jsonify({
            "now": now, "events": events_out, "paused": current["paused"],
            "capture_seen": seen,
            "event_tags": control.event_tags(cfg),
            "cameras": [{"name": n, "events_enabled": camera_events_enabled(cfg, c)}
                        for n, c in ((c.get("name"), c) for c in cfg.get("cameras") or [])
                        if n in all_names],
            "settings": {
                "default_minutes": conf["manual_event_default_minutes"],
                "max_minutes": conf["manual_event_max_minutes"],
                "max_active": conf["manual_event_max_active"],
                "pause_max_hours": conf["pause_max_hours"],
                "overrides_opt_out": conf["manual_event_overrides_opt_out"],
            },
        })

    @app.post("/api/control/event")
    @require_config_auth
    def control_start_event():
        payload = request.get_json(silent=True)
        payload = payload if isinstance(payload, dict) else {}
        minutes = payload.get("minutes")
        cameras = payload.get("cameras", "all")
        if isinstance(cameras, str) and cameras != "all":
            cameras = [cameras]
        reason = payload.get("reason")
        if reason is not None and not isinstance(reason, str):
            return jsonify({"error": "reason must be text"}), 400
        tag = payload.get("tag", control.MANUAL_TAG)
        try:
            res = control.start_event(state["cfg"], cameras, minutes, "web", reason or "",
                                      tag=tag)
        except OSError:
            return control_unavailable("start event")
        if not res["ok"]:
            return control_error(res["code"], res.get("busy"))
        return jsonify({"event": res["event"], "clamped": res["clamped"],
                        "skipped": res["skipped"], "busy": res["busy"]})

    @app.post("/api/control/event/stop")
    @require_config_auth
    def control_stop_event():
        payload = request.get_json(silent=True)
        payload = payload if isinstance(payload, dict) else {}
        event_id = payload.get("id")
        if event_id is not None and not (isinstance(event_id, str)
                                         and control.EVENT_ID_RE.match(event_id)):
            return jsonify({"error": "id is not a valid event id"}), 400
        try:
            stopped = control.stop_events(state["cfg"], event_id, "web")
        except OSError:
            return control_unavailable("stop event")
        if event_id is not None and not stopped:
            return jsonify({"error": "no such event"}), 404
        return jsonify({"stopped": stopped})

    @app.post("/api/control/pause")
    @require_config_auth
    def control_pause():
        payload = request.get_json(silent=True)
        payload = payload if isinstance(payload, dict) else {}
        camera = payload.get("camera")
        if not isinstance(camera, str):
            return control_error("unknown_camera")
        try:
            res = control.pause_camera(state["cfg"], camera, payload.get("minutes"), "web")
        except OSError:
            return control_unavailable("pause")
        if not res["ok"]:
            return control_error(res["code"])
        return jsonify({"paused": camera, "until": res["until"], "clamped": res["clamped"]})

    @app.post("/api/control/resume")
    @require_config_auth
    def control_resume():
        payload = request.get_json(silent=True)
        payload = payload if isinstance(payload, dict) else {}
        camera = payload.get("camera")
        if not (isinstance(camera, str) and camera in control.camera_names(state["cfg"])):
            return control_error("unknown_camera")
        try:
            control.resume_camera(state["cfg"], camera, "web")
        except OSError:
            return control_unavailable("resume")
        return jsonify({"resumed": camera})

    @app.post("/api/sprite-redo")
    @require_config_auth
    def queue_sprite_redo():
        """Queue "remake every hover preview" for tonight's nightly maintenance
        (a request file in the storage root; the build deletes it once done)."""
        payload = request.get_json(silent=True) or {}
        camera = (str(payload.get("camera") or "")).strip() or None
        cfg = state["cfg"]
        if camera and camera not in [c["name"] for c in cfg.get("cameras") or []]:
            return jsonify({"error": "unknown camera"}), 400
        try:
            write_sprite_redo_request(cfg, camera)
        except Exception:
            log.exception("could not queue the preview redo")
            return jsonify({"error": "could not queue the preview redo, see the web service log"}), 500
        return jsonify(read_sprite_redo_request(cfg))

    @app.delete("/api/sprite-redo")
    @require_config_auth
    def cancel_sprite_redo():
        try:
            clear_sprite_redo_request(state["cfg"])
        except Exception:
            log.exception("could not cancel the preview redo")
            return jsonify({"error": "could not cancel the preview redo, see the web service log"}), 500
        return jsonify(read_sprite_redo_request(state["cfg"]))

    @app.get("/api/config")
    @require_config_auth
    def get_config():
        if not state["path"]:
            return jsonify({"error": "no config file path known"}), 400
        if not state["path"].exists():
            return jsonify({"error": "the config file does not exist"}), 404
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
        # RL-54: a config that can't be saved from here, and a stale second copy.
        # The both-exist warning applies only when the default lookup picked
        # this file; an explicit --config / REOLAPSE_CONFIG gets none.
        default_warnings = []
        try:
            if Path(state["path"]).resolve() == Path(common.DEFAULT_CONFIG).resolve():
                default_warnings = list(default_config_path()[1])
        except OSError:
            pass
        return jsonify({
            "config": parsed,
            "path": str(state["path"]),
            "write_problem": config_write_problem(state["path"]),
            "config_warnings": default_warnings,
            "accent_colors": list(ACCENT_COLORS),
            "password_vars": available_password_vars(),
            "mqtt_password_vars": available_mqtt_password_vars(),
            "detected_timezone": detected_tz,
            "sprite_redo": read_sprite_redo_request(state["cfg"]),
            # The ranges for the webapp: settings, so the Config page never
            # hard-codes them (common.WEBAPP_SETTINGS is the one source).
            "webapp_limits": {k: {"default": d, "min": lo, "max": hi}
                              for k, (d, lo, hi) in WEBAPP_SETTINGS.items()},
        })

    @app.get("/api/capture-config")
    @require_config_auth
    def capture_config():
        """Which config.yaml capture is running on (RL-26), so the Config page
        can confirm a save was picked up. {} until capture has written one."""
        data = read_capture_config(state["cfg"]) or {}
        if data:
            data["signature_key"] = signature_key(data.get("signature"))
        return jsonify(data)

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
            on_disk = None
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
            log.exception("config save: writing the config file failed")
            # Built from the errno only: str(exc) can carry paths.
            return jsonify({"error": config_write_error_text(exc, path) or
                            "could not save the config file; see the web service log"}), 500

        # RL-26: the web workers and capture pick the file up by themselves and
        # every build reads it fresh, so the page says only "Saved", then
        # confirms capture applied it (it polls /api/capture-config for this
        # signature). A restart is mentioned only when one is really needed.
        note = "Saved."
        sig_key = signature_key(config_signature(path))
        # Against what is RUNNING, not the previous file: a second save must
        # still name a restart the first one made necessary.
        baseline = state["running"] if state["running"] is not None else on_disk
        restart = restart_needed(baseline, new_cfg) if baseline is not None else []
        try:
            adopt_saved_config()
            if old_root is not None and new_cfg["storage"].get("root") != old_root:
                note += (" On systemd installs, re-run upgrade.sh (with the same REOLAPSE_REF "
                         "you installed with) before restarting, so capture may write to "
                         "the new storage location.")
        except SystemExit as exc:
            # The reason (an unset ${VAR}, a path) goes to the log, not the
            # response: same rule as /api/forecast's fetch errors.
            log.error("config saved, but the web app could not reload it: %s", exc)
            return jsonify({"ok": True, "note": note, "restart_needed": restart,
                            "signature_key": sig_key,
                            "warning": "saved, but the web app could not reload it; "
                                       "see the web service log"})
        return jsonify({"ok": True, "note": note, "restart_needed": restart,
                        "signature_key": sig_key,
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
        except (OSError, yaml.YAMLError):
            log.exception("passcode change: reading the config file failed")
            return jsonify({"error": "could not read the config file; "
                                     "see the web service log"}), 500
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
            log.exception("passcode change: writing the config file failed")
            return jsonify({"error": config_write_error_text(exc, path) or
                            "could not save the passcode; see the web service log"}), 500
        try:
            adopt_saved_config()
        except SystemExit as exc:
            # The log may carry the validation text; the response may not.
            log.error("passcode saved, but reloading the config failed: %s", exc)
            return jsonify({"error": "saved, but this page could not reload the config; "
                                     "see the web service log"}), 500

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
        path = media_path(state["cfg"], camera, vtype, name)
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
        raw_width = request.args.get("w")
        if raw_width is not None:
            # A downscaled copy for the Home page's camera cards (RL-24): made
            # once per new frame, ~40-80 KB instead of 0.4-1.35 MB.
            width = next((w for w in THUMB_WIDTHS if raw_width == str(w)), None)
            if width is None:
                return jsonify({"error": "w must be "
                                + " or ".join(str(w) for w in THUMB_WIDTHS)}), 400
            thumb = make_thumbnail(cfg, camera, path, width)
            if thumb is not None:
                # no-cache, not no-store: the file is revalidated (ETag) on each
                # use, and the page adds &f=<frame> when the frame changes.
                resp = send_from_directory(thumb.parent, thumb.name, mimetype="image/jpeg")
                resp.headers["Cache-Control"] = "no-cache"
                return resp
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
            remove_video_files(path)
        except OSError:
            log.exception("failed to delete %s", path.name)
            return jsonify({"error": f"failed to delete {path.name}; see the web service log"}), 500

        result = {"ok": True, "deleted": f"{camera}/{vtype}/{name}"}
        if vtype == "daily":
            # The day's frames may still be on disk (snapshots are kept a few
            # days). Mark the folder so the nightly retry (RL-30) doesn't rebuild
            # a video that was deleted on purpose, and capture prunes the frames
            # on schedule instead of keeping them for a video that never comes.
            day_dir = snapshots_dir(cfg) / camera / path.stem
            if day_dir.is_dir():
                try:
                    (day_dir / VIDEO_DELETED_MARKER).write_text("", encoding="utf-8")
                except OSError:
                    log.exception("could not mark %s/%s as deleted", camera, path.stem)
                    result["warning"] = (
                        f"{path.name} was deleted, but its snapshots could not be marked, "
                        "so the nightly retry may build it again.")
        if vtype == "events":
            # events.jsonl indexes clips by path; a deleted clip must leave the
            # index in the same request, not 24h later on the next nightly build.
            try:
                import build_timelapse
                result["index_entries_removed"] = build_timelapse.sync_events_index(cfg)
            except Exception:
                app.logger.exception("events index sync failed after deleting %s", path.name)
                result["warning"] = (
                    f"{path.name} was deleted, but the events index could not be "
                    "updated. It will self-heal on the next nightly build.")
        return jsonify(result)

    return app


def wsgi():
    """Gunicorn app factory (webapp/gunicorn.conf.py: wsgi_app = "webapp.app:wsgi()").

    Runs once per worker (preload_app is off), so every worker builds its own
    app from the file and later follows it via the reload hook.
    """
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config_path = config_path_or_default(os.environ.get("REOLAPSE_CONFIG"), log).resolve()
    cfg = load_config(str(config_path))
    # Same as main(): keep serving when storage isn't writable so the Config
    # page can fix it.
    check_storage_writable(cfg["storage"]["root"], log)
    log.info("ReoLapse web v%s worker %s", APP_VERSION, os.getpid())
    return create_app(cfg, config_path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None, help="path to config/config.yaml")
    args = parser.parse_args()

    # Same setup as capture/scheduler/build. Without it Python's fallback only
    # prints WARNING and up, so every INFO line here (build starts, restarts)
    # was silently dropped.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config_path = config_path_or_default(args.config, log).resolve()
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
