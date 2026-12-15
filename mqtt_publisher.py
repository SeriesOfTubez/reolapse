"""Publish ReoLapse's on-disk state to MQTT for Home Assistant, and (opt-in)
accept a small set of commands back.

A daemon thread inside the capture service (`capture.py --loop`) wakes every
`mqtt.publish_interval_seconds`, reads the files capture/build already write (frames, capture_misses.jsonl,
conditions/, build_status.json, storage_stats.json, videos/) and publishes what
changed, using Home Assistant MQTT discovery. By default there are NO command
topics; the only subscription is `<discovery_prefix>/status`, so HA's "birth"
message can trigger a full republish. With `mqtt.commands_enabled: true` it also
subscribes to exactly four command topics (see CommandHandler): start/stop a
manual event, pause/resume one camera, and start today's build. Every command
message is validated strictly; the broker's own login and ACLs remain the real
protection.

Layout of the file:
  * pure helpers (settings parsing, frame/miss/conditions/video readers, payload
    builders) that need no broker and are what the tests exercise;
  * `Publisher`, the thread + paho client wrapper.

The publisher must never break capture: it is a daemon thread, every tick is
wrapped in try/except, and a dead broker is logged once per state change.
Credentials are never logged and never put in a payload.
"""

import atexit
import collections
import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import control
import events
from common import (BuildQueueFull, app_version, local_today, newest_frame, queue_build,
                    read_build_status, read_capture_misses, snapshots_dir, videos_dir)

log = logging.getLogger("reolapse.mqtt")

VIDEO_TYPES = ("daily", "yearly", "events")
MIN_INTERVAL_SECONDS = 10
FORECAST_REFRESH_SECONDS = 30 * 60
SLUG_RE = re.compile(r"^[a-z0-9_-]+$")
PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$")
# Keys whose change means the connection itself must be rebuilt.
CONN_KEYS = ("host", "port", "username", "password", "tls", "tls_ca",
             "client_id", "node_id", "discovery_prefix", "commands_enabled")
# The command channel (RL-6 phase 2). Keep COMMAND_RATE_MAX in step with
# config_validation.COMMAND_RATE_MAX.
COMMAND_RATE_DEFAULT = 20
COMMAND_RATE_MAX = 600
MAX_COMMAND_BYTES = 512
STATE_FIELDS = ("state_topic", "json_attributes_topic", "url_topic")
ONLINE, OFFLINE = "online", "offline"
NONE_PAYLOAD = "None"   # HA MQTT entities read this as "unknown"


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def slugify(name):
    """Camera name -> object-id fragment: lowercase, '-' -> '_'."""
    return str(name).lower().replace("-", "_")


def parse_settings(raw):
    """(settings, error) from the raw `mqtt:` config section.

    settings is None with error None when MQTT is simply off, and None with a
    message when it is on but unusable (so the caller can log it once).
    """
    raw = raw or {}
    if not raw.get("enabled"):
        return None, None
    host = str(raw.get("host") or "").strip()
    if not host:
        return None, "mqtt.host is empty"
    try:
        port = int(raw.get("port") or 1883)
    except (TypeError, ValueError):
        return None, "mqtt.port must be a number"
    if not 1 <= port <= 65535:
        return None, "mqtt.port must be between 1 and 65535"
    node_id = str(raw.get("node_id") or "reolapse")
    if not SLUG_RE.match(node_id):
        return None, "mqtt.node_id may only contain a-z, 0-9, '_' and '-'"
    prefix = str(raw.get("discovery_prefix") or "homeassistant").strip("/")
    if not PREFIX_RE.match(prefix):
        return None, "mqtt.discovery_prefix contains characters MQTT topics can't carry safely"
    base_url = str(raw.get("base_url") or "").strip().rstrip("/")
    if base_url and not re.match(r"^https?://[^\s]+$", base_url):
        return None, "mqtt.base_url must start with http:// or https://"
    try:
        interval = max(MIN_INTERVAL_SECONDS, int(raw.get("publish_interval_seconds") or 30))
    except (TypeError, ValueError):
        interval = 30
    try:
        rate = int(raw.get("command_rate_per_minute") or COMMAND_RATE_DEFAULT)
    except (TypeError, ValueError):
        rate = COMMAND_RATE_DEFAULT
    rate = min(max(1, rate), COMMAND_RATE_MAX)
    return {
        "commands_enabled": raw.get("commands_enabled") is True,
        "command_rate": rate,
        "host": host,
        "port": port,
        "username": str(raw.get("username") or ""),
        "password": str(raw.get("password") or ""),
        "tls": bool(raw.get("tls")),
        "tls_ca": str(raw.get("tls_ca") or "").strip(),
        "client_id": str(raw.get("client_id") or f"reolapse-{node_id}"),
        "node_id": node_id,
        "discovery_prefix": prefix,
        "base_url": base_url,
        "interval": interval,
    }, None


def ha_internal_host(host):
    """True for broker names that only resolve inside Home Assistant's own
    container network. HA's Mosquitto add-on docs give `core-mosquitto` as the
    broker address, which is right for HA add-ons but unreachable from a
    separate ReoLapse host, and an easy thing to copy."""
    h = str(host or "").strip().lower().rstrip(".")
    return h == "core-mosquitto" or h.endswith(".local.hass.io")


HA_INTERNAL_HINT = ("only resolves inside Home Assistant; use your Home Assistant "
                    "machine's IP address or hostname instead")


def conn_signature(settings):
    return tuple(settings[k] for k in CONN_KEYS)


def command_topics(settings, cameras):
    """{topic: command} for every command topic, nothing wider: three global
    ones and one pause switch per camera. `cameras` is [(name, slug)]."""
    node = settings["node_id"]
    out = {f"{base_topic(node)}/cmd/event": "event",
           f"{base_topic(node)}/cmd/event_stop": "event_stop",
           f"{base_topic(node)}/cmd/build": "build"}
    for _name, slug in cameras:
        out[f"{base_topic(node)}/{slug}/cmd/pause"] = "pause"
    return out


def result_topic(node_id):
    return f"{base_topic(node_id)}/cmd/result"


def configured_cameras(cfg):
    """[(name, slug)] for cameras usable as MQTT objects. Names that don't
    slugify to a topic-safe id, or collide after slugifying, are skipped."""
    out, seen = [], set()
    for cam in cfg.get("cameras") or []:
        name = str((cam or {}).get("name") or "")
        slug = slugify(name)
        if not name or not SLUG_RE.match(slug):
            log.warning("skipping camera %r for MQTT: name is not topic-safe", name)
            continue
        if slug in seen:
            log.warning("skipping camera %r for MQTT: collides with another camera "
                        "after lowercasing", name)
            continue
        seen.add(slug)
        out.append((name, slug))
    return out


# --------------------------------------------------------------------------
# Topics
# --------------------------------------------------------------------------

def base_topic(node_id):
    return f"reolapse/{node_id}"


def status_topic(node_id):
    return f"{base_topic(node_id)}/status"


def birth_topic(prefix):
    return f"{prefix}/status"


def cam_topic(node_id, slug, leaf):
    return f"{base_topic(node_id)}/camera/{slug}/{leaf}"


def glob_topic(node_id, leaf):
    return f"{base_topic(node_id)}/{leaf}"


EVENT_TOPIC_LEAF = "event/video_built"


# --------------------------------------------------------------------------
# State readers (pure: filesystem in, plain values out)
# --------------------------------------------------------------------------

def _miss_epoch(ts):
    """Epoch seconds for a capture_misses.jsonl `ts`. record_capture_miss writes
    naive host-local `datetime.now()` text, and a naive datetime's .timestamp()
    is interpreted as host-local too, so this round-trips exactly (no assumption
    about capture.timezone, which the miss log does not use)."""
    try:
        return datetime.strptime(str(ts), "%Y-%m-%d %H:%M:%S").timestamp()
    except (TypeError, ValueError):
        return None


def iso_local(epoch):
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def frame_mtime(cfg, camera):
    """mtime of the camera's newest frame (see common.newest_frame), or None."""
    path = newest_frame(cfg, camera)
    if path is None:
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def capture_problem(last_frame_mtime, last_miss_epoch):
    """True when the newest recorded miss is more recent than the newest frame.

    Deliberately NOT "frame is old": a camera legitimately stops outside its
    capture window. A recorded miss that no later frame has superseded means
    the last thing capture tried for this camera failed. A dead capture process
    records nothing and is invisible here; alert on `Last capture` age for that.
    The frame mtime is floored to whole seconds because miss timestamps are.
    """
    if last_miss_epoch is None:
        return False
    if last_frame_mtime is None:
        return True
    return last_miss_epoch > int(last_frame_mtime)


def miss_summary(misses, camera, today_iso):
    """(newest_epoch, newest_reason, count_today) for one camera."""
    newest, reason, today = None, None, 0
    for m in misses:
        if m.get("camera") != camera:
            continue
        epoch = _miss_epoch(m.get("ts"))
        if epoch is None:
            continue
        if str(m.get("ts", "")).startswith(today_iso):
            today += 1
        if newest is None or epoch >= newest:
            newest, reason = epoch, m.get("reason")
    return newest, reason, today


def read_current_conditions(cfg):
    """{"tags": [...], "detail": {...}, "ts": str} from the newest conditions
    log, or None when nothing has ever been logged.

    capture only appends a line when the tag set CHANGES, so the current state is
    the last valid line of the newest file, and today's file may not exist.
    Unparseable lines (an interrupted append) are skipped.
    """
    d = Path(cfg["storage"]["root"]) / "conditions"
    try:
        files = sorted(d.glob("*.jsonl"), key=lambda p: p.name, reverse=True)
    except OSError:
        return None
    for f in files:
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or not isinstance(entry.get("tags"), list):
                continue
            detail = entry.get("detail") if isinstance(entry.get("detail"), dict) else {}
            return {"tags": sorted(str(t) for t in entry["tags"]),
                    "detail": detail, "ts": entry.get("ts")}
    return None


def manual_events(cfg, now=None):
    """Live manual events from control.json (never raises)."""
    try:
        return control.read(cfg, now)["events"]
    except Exception:
        log.debug("could not read the control state", exc_info=True)
        return []


def current_tags(cfg):
    """Active tags, treating the log as stale (empty) when no tag source is
    enabled: capture then never refreshes it, so an old line must not pin a
    burst ON forever. `manual` comes from control.json, not from the log: it is
    present exactly while a live manual event exists, whether or not any tag
    source is on."""
    ev = cfg.get("events") or {}
    cond = {"tags": [], "detail": {}, "ts": None}
    if ev.get("weather_enabled") or ev.get("lunar_enabled") or ev.get("season_enabled"):
        logged = read_current_conditions(cfg)
        if logged:
            cond = {"tags": [t for t in logged["tags"] if t != control.MANUAL_TAG],
                    "detail": {k: v for k, v in logged["detail"].items()
                               if k != control.MANUAL_TAG},
                    "ts": logged["ts"]}
    live = manual_events(cfg)
    if live:
        # Global, not per camera: the burst sensor says "something is bursting",
        # whichever tag the live on-demand events carry and whichever cameras
        # they cover (per-camera burst state is not published).
        for tag in sorted({e["tag"] for e in live}):
            evs = [e for e in live if e["tag"] == tag]
            cond["tags"] = sorted(set(cond["tags"]) | {tag})
            reasons = list(dict.fromkeys(e["reason"] for e in evs if e["reason"]))
            cond["detail"][tag] = "; ".join(reasons) or "on-demand event"
        cond["on_demand"] = True
        if cond["ts"] is None:
            first = min(e["started"] for e in live)
            cond["ts"] = datetime.fromtimestamp(first).strftime("%Y-%m-%d %H:%M:%S")
    return cond


def burst_state(cfg, conditions=None):
    """(active, tags, since_iso). Burst tags come from events.burst_tags, the
    same key capture.Conditions.interval reads (it has no built-in default, so
    an unset key means no tag ever bursts). A manual event always bursts."""
    cond = conditions if conditions is not None else current_tags(cfg)
    burst_tags = set(events.effective_tags(cfg, "burst_tags"))
    active = bool(burst_tags & (set(cond["tags"]) - {control.MANUAL_TAG})
                  or control.MANUAL_TAG in cond["tags"] or cond.get("on_demand"))
    since = None
    epoch = _miss_epoch(cond.get("ts"))
    if epoch is not None:
        since = iso_local(epoch)
    return active, cond["tags"], since


def manual_attributes(cfg):
    """(active, attrs) for the "On-demand event active" sensor."""
    live = manual_events(cfg)
    if not live:
        return False, {}
    cams = None if any(e["cameras"] is None for e in live) else sorted(
        {c for e in live for c in e["cameras"]})
    first = min(live, key=lambda e: e["started"])
    return True, {"cameras": "all" if cams is None else cams,
                  "tags": sorted({e["tag"] for e in live}),
                  "until": iso_local(max(e["expires"] for e in live)),
                  "source": first["source"]}


def list_videos(cfg):
    """Set of (camera, type, stem) for every finished .mp4. Videos are written
    to .part and os.replace()d, so *.mp4 never matches a half-written file."""
    out = set()
    root = videos_dir(cfg)
    try:
        cams = [d for d in root.iterdir() if d.is_dir()]
    except OSError:
        return out
    for cam in cams:
        for vtype in VIDEO_TYPES:
            try:
                for f in (cam / vtype).glob("*.mp4"):
                    out.add((cam.name, vtype, f.stem))
            except OSError:
                continue
    return out


def new_videos(previous, current):
    """Videos in `current` not in `previous`, in a stable order. With
    previous=None (no baseline yet) nothing is new: the first look at the disk
    is the baseline, never a burst of events."""
    if previous is None:
        return []
    return sorted(current - previous)


def video_event_payload(video, base_url):
    cam, vtype, stem = video
    payload = {"event_type": vtype, "camera": cam, "label": stem}
    if base_url:
        payload["url"] = f"{base_url}/videos/{quote(cam)}/{vtype}/{quote(stem)}.mp4"
    return payload


def read_storage(cfg):
    """(disk_free_gb, storage_used_gb, runway_days). The free space is read from
    the disk now (RL-56: the file is only rewritten by a build, so a full disk
    kept reporting the last build's number); the used size and runway come from
    storage_stats.json and are None when the file or key is missing."""
    try:
        import storage_stats
        free = storage_stats.live_disk(cfg)["disk_free_gb"]
    except Exception:
        free = None
    path = Path(cfg["storage"]["root"]) / "storage_stats.json"
    try:
        system = (json.loads(path.read_text(encoding="utf-8")) or {}).get("system") or {}
    except (OSError, ValueError, AttributeError):
        return free, None, None
    runway = (system.get("forecast") or {}).get("runway_days")
    return (free if free is not None else system.get("disk_free_gb"),
            system.get("grand_total_gb"), runway)


def summarize_forecast(payload):
    """(state, attributes) for the soonest upcoming event in a forecast.get_forecast
    payload. Days arrive in date order; the first event of the first day with
    any is the soonest."""
    for day in (payload or {}).get("days") or []:
        for ev in day.get("events") or []:
            headline = ev.get("headline") or ev.get("kind") or "event"
            attrs = {"date": day.get("date"), "kind": ev.get("kind"),
                     "days_away": day.get("lead_days")}
            for key in ("agreement", "probability", "window"):
                if ev.get(key) is not None:
                    attrs[key] = ev[key]
            return f"{headline} on {day.get('date')}", attrs
    return "none", {}


def update_state(info, installed):
    """JSON for HA's MQTT update entity. Unknown latest -> report installed for
    both so HA shows 'up to date' instead of 'unknown'."""
    latest = (info or {}).get("latest_version") or installed
    out = {"installed_version": installed, "latest_version": latest}
    url = (info or {}).get("release_url")
    if url:
        out["release_url"] = url
    return out


def build_attributes(status):
    """Everything in the build status except the state and its noisy epoch
    heartbeat fields."""
    drop = {"state", "heartbeat_epoch", "started_epoch"}
    return {k: v for k, v in (status or {}).items() if k not in drop}


# --------------------------------------------------------------------------
# Payload builders
# --------------------------------------------------------------------------

def _js(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def build_discovery(settings, cameras, version):
    """{config_topic: payload_dict} for every entity. Pure: no I/O."""
    node = settings["node_id"]
    prefix = settings["discovery_prefix"]
    base_url = settings["base_url"]
    device = {"identifiers": [f"reolapse_{node}"], "name": "ReoLapse",
              "manufacturer": "ReoLapse", "sw_version": version}
    if base_url:
        device["configuration_url"] = base_url
    avail = status_topic(node)
    out = {}

    def add(component, object_id, name, **fields):
        payload = {"name": name, "unique_id": f"reolapse_{node}_{object_id}",
                   "availability_topic": avail, "has_entity_name": True,
                   "device": device}
        payload.update(fields)
        out[f"{prefix}/{component}/{node}/{object_id}/config"] = payload

    for name, slug in cameras:
        add("sensor", f"{slug}_last_capture", f"{name} last capture",
            device_class="timestamp",
            state_topic=cam_topic(node, slug, "last_capture"))
        add("binary_sensor", f"{slug}_capture_problem", f"{name} capture problem",
            device_class="problem", payload_on="ON", payload_off="OFF",
            state_topic=cam_topic(node, slug, "capture_problem"),
            json_attributes_topic=cam_topic(node, slug, "capture_problem_attrs"))
        add("sensor", f"{slug}_misses_today", f"{name} misses today",
            state_class="measurement", icon="mdi:camera-off",
            state_topic=cam_topic(node, slug, "misses_today"))
        if base_url:
            add("image", f"{slug}_latest_frame", f"{name} latest frame",
                url_topic=cam_topic(node, slug, "latest_frame_url"))

    add("binary_sensor", "burst_active", "Burst active",
        payload_on="ON", payload_off="OFF",
        state_topic=glob_topic(node, "burst_active"),
        json_attributes_topic=glob_topic(node, "burst_active_attrs"))
    add("sensor", "conditions", "Conditions",
        state_topic=glob_topic(node, "conditions"),
        json_attributes_topic=glob_topic(node, "conditions_attrs"))
    add("sensor", "build", "Build",
        state_topic=glob_topic(node, "build"),
        json_attributes_topic=glob_topic(node, "build_attrs"))
    add("event", "video_built", "Video built",
        event_types=list(VIDEO_TYPES),
        state_topic=glob_topic(node, EVENT_TOPIC_LEAF))
    add("sensor", "disk_free", "Disk free",
        device_class="data_size", unit_of_measurement="GB",
        state_class="measurement", entity_category="diagnostic",
        state_topic=glob_topic(node, "disk_free"))
    add("sensor", "storage_used", "Storage used",
        device_class="data_size", unit_of_measurement="GB",
        state_class="measurement", entity_category="diagnostic",
        state_topic=glob_topic(node, "storage_used"))
    add("sensor", "disk_runway", "Disk runway",
        device_class="duration", unit_of_measurement="d",
        state_class="measurement", entity_category="diagnostic",
        state_topic=glob_topic(node, "disk_runway"))
    add("sensor", "next_forecast_event", "Next forecast event",
        icon="mdi:weather-lightning-rainy",
        state_topic=glob_topic(node, "next_forecast_event"),
        json_attributes_topic=glob_topic(node, "next_forecast_event_attrs"))
    add("update", "reolapse", "ReoLapse",
        state_topic=glob_topic(node, "update"))
    if settings.get("commands_enabled"):
        add("binary_sensor", "manual_active", "On-demand event active",
            payload_on="ON", payload_off="OFF",
            state_topic=glob_topic(node, "manual_active"),
            json_attributes_topic=glob_topic(node, "manual_active_attrs"))
        add("button", "start_event", "Start on-demand event", retain=False,
            command_topic=f"{base_topic(node)}/cmd/event", payload_press='{"camera":"all"}')
        add("button", "stop_manual", "Stop on-demand events", retain=False,
            command_topic=f"{base_topic(node)}/cmd/event_stop", payload_press="{}")
        add("button", "build_now", "Build now", retain=False,
            command_topic=f"{base_topic(node)}/cmd/build", payload_press="{}")
        for name, slug in cameras:
            add("switch", f"{slug}_paused", f"{name} capture paused", retain=False,
                payload_on="ON", payload_off="OFF", state_on="ON", state_off="OFF",
                state_topic=cam_topic(node, slug, "paused"),
                command_topic=f"{base_topic(node)}/{slug}/cmd/pause")
    return out


def owned_topics(payload):
    """The state topics a discovery payload points at (what to clear when its
    entity is removed)."""
    return [payload[k] for k in STATE_FIELDS if payload.get(k)]


def build_states(cfg, settings, tz):
    """{topic: payload_str} for everything derived from files on disk. Excludes
    the pieces that need slow or stateful calls (forecast, update check, video
    events), which the Publisher adds."""
    node = settings["node_id"]
    base_url = settings["base_url"]
    out = {}
    misses = read_capture_misses(cfg)
    today_iso = local_today(tz).isoformat()

    for name, slug in configured_cameras(cfg):
        mtime = frame_mtime(cfg, name)
        out[cam_topic(node, slug, "last_capture")] = (
            iso_local(mtime) if mtime is not None else NONE_PAYLOAD)
        miss_epoch, reason, today = miss_summary(misses, name, today_iso)
        out[cam_topic(node, slug, "capture_problem")] = (
            "ON" if capture_problem(mtime, miss_epoch) else "OFF")
        out[cam_topic(node, slug, "capture_problem_attrs")] = _js({
            "last_miss_reason": reason,
            "last_miss_at": iso_local(miss_epoch) if miss_epoch is not None else None})
        out[cam_topic(node, slug, "misses_today")] = str(today)
        if base_url and mtime is not None:
            out[cam_topic(node, slug, "latest_frame_url")] = (
                f"{base_url}/api/cameras/{quote(name)}/latest.jpg?t={int(mtime)}")

    cond = current_tags(cfg)
    active, tags, since = burst_state(cfg, cond)
    out[glob_topic(node, "burst_active")] = "ON" if active else "OFF"
    out[glob_topic(node, "burst_active_attrs")] = _js({"tags": tags, "since": since})
    out[glob_topic(node, "conditions")] = (", ".join(tags) or "clear")[:255]
    out[glob_topic(node, "conditions_attrs")] = _js(cond["detail"])

    if settings.get("commands_enabled"):
        try:
            paused = set(control.read(cfg)["paused"])
        except Exception:
            paused = set()
        for name, slug in configured_cameras(cfg):
            out[cam_topic(node, slug, "paused")] = "ON" if name in paused else "OFF"
        active, attrs = manual_attributes(cfg)
        out[glob_topic(node, "manual_active")] = "ON" if active else "OFF"
        out[glob_topic(node, "manual_active_attrs")] = _js(attrs)

    status = read_build_status(cfg)
    out[glob_topic(node, "build")] = str(status.get("state", "idle"))
    out[glob_topic(node, "build_attrs")] = _js(build_attributes(status))

    free, used, runway = read_storage(cfg)
    for leaf, val in (("disk_free", free), ("storage_used", used), ("disk_runway", runway)):
        out[glob_topic(node, leaf)] = NONE_PAYLOAD if val is None else str(val)
    return out


# --------------------------------------------------------------------------
# Commands (RL-6 phase 2) -- opt-in, strictly validated
# --------------------------------------------------------------------------

EVENT_KEYS = {"minutes", "camera", "reason", "tag"}


class CommandHandler:
    """Validates and runs command messages. It runs on paho's network thread, so
    it only validates, calls control.*, publishes a result and wakes the
    publisher; a build is launched detached and never waited for.

    This is the security boundary of the channel:
      * retained messages are ignored (they would replay on every reconnect);
      * payloads over MAX_COMMAND_BYTES, non-UTF-8, non-JSON, unknown keys,
        non-integer/boolean/negative minutes and unknown cameras are rejected;
      * at most `command_rate` messages per minute are processed; the rest are
        dropped with ONE log line per minute;
      * it writes control.json and queues the build, nothing else.
    Result messages carry fixed phrases, never the raw payload."""

    def __init__(self, get_cfg, tz_fn, publish, wake, clock=time.monotonic):
        self._get_cfg = get_cfg
        self._tz_fn = tz_fn
        self._publish = publish
        self._wake = wake
        self._clock = clock
        self._lock = threading.Lock()
        self._recent = collections.deque()
        self._dropped_logged = None

    def _allow(self, rate):
        now = self._clock()
        with self._lock:
            while self._recent and now - self._recent[0] >= 60:
                self._recent.popleft()
            if len(self._recent) >= rate:
                if self._dropped_logged is None or now - self._dropped_logged >= 60:
                    self._dropped_logged = now
                    log.warning("MQTT command rate limit (%d/min) reached; dropping "
                                "further commands", rate)
                return False
            self._recent.append(now)
            return True

    def handle(self, settings, topic, payload, retain):
        """Process one message. Returns the result dict that was published, or
        None when the message was ignored (retained, rate-limited, unknown)."""
        if retain:
            log.debug("ignoring retained message on %s", topic)
            return None
        cfg = self._get_cfg()
        cameras = configured_cameras(cfg)
        command = command_topics(settings, cameras).get(topic)
        if command is None:
            return None
        if not self._allow(settings.get("command_rate", COMMAND_RATE_DEFAULT)):
            return None
        try:
            result = self._run(cfg, settings, command, topic, payload, cameras)
        except OSError:
            log.exception("MQTT command %s could not be saved", command)
            result = self._fail(command, "could not save the change, see the capture log")
        except Exception:
            log.exception("MQTT command %s failed", command)
            result = self._fail(command, "command failed, see the capture log")
        self._publish(result_topic(settings["node_id"]), json.dumps(result), False)
        self._wake()
        return result

    @staticmethod
    def _fail(command, message):
        return {"command": command, "ok": False, "message": message}

    @staticmethod
    def _decode(payload):
        if len(payload) > MAX_COMMAND_BYTES:
            return None, "payload too large"
        try:
            return payload.decode("utf-8"), None
        except UnicodeDecodeError:
            return None, "payload is not valid UTF-8"

    def _json_object(self, payload, allow_empty=False):
        text, err = self._decode(payload)
        if err:
            return None, err
        if allow_empty and not text.strip():
            return {}, None
        try:
            obj = json.loads(text)
        except ValueError:
            return None, "payload is not valid JSON"
        if not isinstance(obj, dict):
            return None, "payload must be a JSON object"
        return obj, None

    @staticmethod
    def _camera(cameras, value):
        """The configured camera name for a name or slug given exactly."""
        if not isinstance(value, str):
            return None
        for name, slug in cameras:
            if value == name or value == slug:
                return name
        return None

    def _run(self, cfg, settings, command, topic, payload, cameras):
        if command == "pause":
            text, err = self._decode(payload)
            if err:
                return self._fail(command, err)
            name = next(n for n, slug in cameras
                        if topic == f"{base_topic(settings['node_id'])}/{slug}/cmd/pause")
            if text == "ON":
                res = control.pause_camera(cfg, name, None, "mqtt")
                return {"command": command, "ok": True, "message": "camera paused",
                        **({"clamped": True} if res.get("clamped") else {})}
            if text == "OFF":
                control.resume_camera(cfg, name, "mqtt")
                return {"command": command, "ok": True, "message": "camera resumed"}
            return self._fail(command, "payload must be ON or OFF")

        if command == "event_stop":
            obj, err = self._json_object(payload, allow_empty=True)
            if err:
                return self._fail(command, err)
            if set(obj) - {"id"}:
                return self._fail(command, "unknown key in payload")
            event_id = obj.get("id")
            if "id" in obj and not (isinstance(event_id, str)
                                    and control.EVENT_ID_RE.match(event_id)):
                return self._fail(command, "id is not a valid event id")
            stopped = control.stop_events(cfg, event_id, "mqtt")
            if event_id is not None and not stopped:
                return self._fail(command, "no such event")
            return {"command": command, "ok": True,
                    "message": "manual events stopped" if stopped else "no manual events were running"}

        obj, err = self._json_object(payload)
        if err:
            return self._fail(command, err)

        if command == "build":
            if set(obj) - {"camera"}:
                return self._fail(command, "unknown key in payload")
            camera = None
            if "camera" in obj:
                camera = self._camera(cameras, obj["camera"])
                if camera is None:
                    return self._fail(command, "unknown camera")
            return self._build(cfg, camera)

        # event
        if set(obj) - EVENT_KEYS:
            return self._fail(command, "unknown key in payload")
        minutes = obj.get("minutes")
        if "minutes" in obj and (isinstance(minutes, bool) or not isinstance(minutes, int)
                                 or minutes < 1):
            return self._fail(command, "minutes must be a whole number above zero")
        reason = obj.get("reason", "")
        if not isinstance(reason, str):
            return self._fail(command, "reason must be text")
        tag = obj.get("tag", control.MANUAL_TAG)
        if not isinstance(tag, str) or tag not in control.event_tags(cfg):
            return self._fail(command, "unknown tag")
        target = "all"
        if "camera" in obj:
            if obj["camera"] == "all":
                target = "all"
            else:
                camera = self._camera(cameras, obj["camera"])
                if camera is None:
                    return self._fail(command, "unknown camera")
                target = [camera]
        res = control.start_event(cfg, target, minutes, "mqtt", reason, tag=tag)
        if not res["ok"]:
            msg = {"no_eligible_camera": "no camera that takes part in events matched",
                   "event_active": "event already active",
                   "bad_tag": "unknown tag",
                   "too_many_active": "too many on-demand events are already running"
                   }.get(res["code"], "request refused")
            return self._fail(command, msg)
        out = {"command": command, "ok": True,
               "message": "event started (minutes clamped)" if res["clamped"] else "event started",
               "id": res["event"]["id"]}
        if res["clamped"]:
            out["clamped"] = True
        if res["skipped"]:
            out["skipped"] = res["skipped"]
        if res.get("busy"):
            out["busy"] = sorted(res["busy"])
        return out

    def _build(self, cfg, camera):
        if read_build_status(cfg).get("state") == "running":
            return self._fail("build", "busy: a build is already running")
        date = local_today(self._tz_fn())
        # Queued, not run here (RL-45): the build runner is the only process
        # with the GPU, and capture (where this runs) must not encode.
        try:
            _request, created = queue_build(cfg, source="mqtt", kind="daily",
                                            date=date.isoformat(), camera=camera)
        except BuildQueueFull:
            return self._fail("build", "busy: too many builds are already queued")
        except (OSError, ValueError):
            log.exception("MQTT command: could not queue today's build")
            return self._fail("build", "could not queue the build")
        log.info("MQTT command: %s today's build (%s)",
                 "queued" if created else "already queued", camera or "all cameras")
        return {"command": "build", "ok": True,
                "message": "build queued" if created else "build already queued"}


# --------------------------------------------------------------------------
# The publisher thread
# --------------------------------------------------------------------------

class Publisher:
    """Background publisher. `get_cfg()` returns the config (capture passes a getter
    that follows its live config reload, RL-26),
    `tz_fn()` the resolved capture tzinfo, and `update_fn()` the cached
    update_check.check_for_update() dict. All three are injected so this module
    stays independent of its caller."""

    def __init__(self, get_cfg, tz_fn=None, update_fn=None, forecast_fn=None):
        self._get_cfg = get_cfg
        self._commands = None
        self._tz_fn = tz_fn or (lambda: None)
        self._update_fn = update_fn
        self._forecast_fn = forecast_fn
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._need_full = threading.Event()
        self._connected = threading.Event()
        self._client = None
        self._sig = None
        self._settings = None
        self._cache = {}              # topic -> last published payload
        self._owned = None            # config_topic -> [state topics], from disk
        self._videos = None           # baseline set, None until first look
        self._forecast = (None, ("none", {}))   # (fetched_at, (state, attrs))
        self._conn_logged = None      # last connection state we logged
        self._closing = False         # True while we disconnect on purpose
        self._last_error = None

    # -- lifecycle -----------------------------------------------------------

    def start(self):
        """Start the thread once; later calls are no-ops while it is alive."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="mqtt-publisher",
                                            daemon=True)
            self._thread.start()
            return True

    def stop(self):
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=5)
        self._disconnect(publish_offline=True)

    def _run(self):
        log.info("MQTT publisher thread started")
        interval = MIN_INTERVAL_SECONDS
        while not self._stop.is_set():
            try:
                interval = self.tick() or MIN_INTERVAL_SECONDS
            except Exception:
                log.exception("MQTT publisher tick failed")
            self._wake.wait(timeout=interval)
            self._wake.clear()

    # -- one pass ------------------------------------------------------------

    def tick(self):
        """One publish pass. Returns the seconds to sleep before the next."""
        cfg = self._get_cfg()
        settings, err = parse_settings(cfg.get("mqtt"))
        if settings is None:
            if err and err != self._last_error:
                log.warning("MQTT disabled until fixed: %s", err)
            self._last_error = err
            self._videos = None            # re-baseline if it is enabled again
            self._disconnect(publish_offline=True)
            return MIN_INTERVAL_SECONDS
        self._last_error = None

        sig = conn_signature(settings)
        if self._client is None or sig != self._sig:
            self._disconnect(publish_offline=True)
            self._open(settings, sig)
        self._settings = settings

        # Diff videos every tick (connected or not) so the baseline never goes
        # stale; an event for a video built during an outage is dropped, not
        # delivered late.
        current = list_videos(cfg)
        fresh = new_videos(self._videos, current)
        self._videos = current

        if self._connected.is_set():
            self._publish_all(cfg, settings, fresh)
        return settings["interval"]

    def _publish_all(self, cfg, settings, fresh_videos):
        node = settings["node_id"]
        if self._need_full.is_set():
            self._need_full.clear()
            self._cache.clear()

        cameras = configured_cameras(cfg)
        discovery = build_discovery(settings, cameras, app_version())
        self._sync_removed(cfg, discovery)
        for topic, payload in discovery.items():
            self._publish_changed(topic, _js(payload))
        self._publish_changed(status_topic(node), ONLINE)

        states = build_states(cfg, settings, self._tz_fn())
        self._add_forecast(cfg, settings, states)
        self._add_update(states, node)
        for topic, payload in states.items():
            self._publish_changed(topic, payload)

        for video in fresh_videos:
            self._publish(glob_topic(node, EVENT_TOPIC_LEAF),
                          _js(video_event_payload(video, settings["base_url"])),
                          retain=False)

    def _add_forecast(self, cfg, settings, states):
        node = settings["node_id"]
        ev = cfg.get("events") or {}
        if not (ev.get("weather_enabled") or ev.get("lunar_enabled")):
            result = ("none", {})
        else:
            fetched, result = self._forecast
            if fetched is None or time.time() - fetched >= FORECAST_REFRESH_SECONDS:
                try:
                    result = summarize_forecast(self._fetch_forecast(cfg))
                except Exception:
                    log.warning("forecast lookup failed; keeping the last value", exc_info=True)
                self._forecast = (time.time(), result)   # also after a failure: don't retry every tick
        states[glob_topic(node, "next_forecast_event")] = result[0]
        states[glob_topic(node, "next_forecast_event_attrs")] = _js(result[1])

    def _fetch_forecast(self, cfg):
        if self._forecast_fn is not None:
            return self._forecast_fn(cfg)
        import forecast
        days = (cfg.get("events") or {}).get("forecast_days") or forecast.DEFAULT_FORECAST_DAYS
        return forecast.get_forecast(cfg, Path(cfg["storage"]["root"]) / "ephemeris", int(days))

    def _add_update(self, states, node):
        info = None
        if self._update_fn is not None:
            try:
                info = self._update_fn()
            except Exception:
                log.warning("update check failed", exc_info=True)
        states[glob_topic(node, "update")] = _js(update_state(info, app_version()))

    # -- discovery bookkeeping ----------------------------------------------

    def _owned_path(self, cfg):
        return Path(cfg["storage"]["root"]) / "mqtt_discovery.json"

    def _sync_removed(self, cfg, discovery):
        """Clear (empty retained payload) any entity we published before that is
        no longer wanted — a removed camera, or a changed node_id. The set of
        previously published topics lives in <storage>/mqtt_discovery.json so a
        camera removed while the capture service was down is still cleaned up."""
        path = self._owned_path(cfg)
        if self._owned is None:
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                self._owned = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                self._owned = {}
        wanted = {t: owned_topics(p) for t, p in discovery.items()}
        for topic in [t for t in self._owned if t not in wanted]:
            for t in [topic] + list(self._owned[topic]):
                self._publish(t, "", retain=True)
                self._cache.pop(t, None)
            log.info("removed MQTT entity %s", topic)
        if wanted != self._owned:
            self._owned = wanted
            try:
                path.write_text(json.dumps(wanted), encoding="utf-8")
            except OSError:
                log.debug("could not persist %s", path, exc_info=True)

    # -- paho plumbing -------------------------------------------------------

    def _publish(self, topic, payload, retain=True):
        client = self._client
        if client is not None:
            client.publish(topic, payload, qos=1, retain=retain)

    def _publish_changed(self, topic, payload):
        if self._cache.get(topic) == payload:
            return
        self._publish(topic, payload, retain=True)
        self._cache[topic] = payload

    def _on_disconnect(self, host, port, reason):
        self._connected.clear()
        if self._closing:
            # We hung up on purpose (stop, or new settings): not a fault.
            log.info("MQTT disconnected from %s:%s (settings changed or stopping)", host, port)
            return
        self._log_conn("down", "MQTT disconnected from %s:%s (%s); reconnecting",
                       host, port, reason)

    def _log_conn(self, state, msg, *args):
        """Log a connection transition once, not once per retry."""
        if state != self._conn_logged:
            self._conn_logged = state
            log.warning(msg, *args) if state == "down" else log.info(msg, *args)

    def _open(self, settings, sig):
        import paho.mqtt.client as mqtt
        node = settings["node_id"]
        self._closing = False
        client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                             client_id=settings["client_id"])
        if settings["username"]:
            client.username_pw_set(settings["username"], settings["password"] or None)
        if settings["tls"]:
            # Verification stays on (no tls_insecure_set): system CAs, or the
            # configured CA for a self-signed broker.
            client.tls_set(ca_certs=settings["tls_ca"] or None)
        client.will_set(status_topic(node), OFFLINE, qos=1, retain=True)
        client.reconnect_delay_set(min_delay=1, max_delay=120)
        host, port = settings["host"], settings["port"]
        birth = birth_topic(settings["discovery_prefix"])
        commands = None
        if settings["commands_enabled"]:
            commands = CommandHandler(
                self._get_cfg, self._tz_fn,
                lambda topic, payload, retain: self._publish(topic, payload, retain=retain),
                self._wake.set)
        self._commands = commands

        def on_connect(c, _ud, _flags, reason, _props=None):
            if reason.is_failure:
                self._log_conn("down", "MQTT broker %s:%s refused the connection: %s",
                               host, port, reason)
                return
            c.subscribe(birth, qos=1)
            if commands is not None:       # opt-in: exactly these, never a wildcard
                for topic in command_topics(self._settings or settings,
                                            configured_cameras(self._get_cfg())):
                    c.subscribe(topic, qos=1)
            self._connected.set()
            self._need_full.set()
            self._log_conn("up", "MQTT connected to %s:%s", host, port)
            self._wake.set()

        def on_connect_fail(_c, _ud):
            if ha_internal_host(host):
                self._log_conn("down", "MQTT cannot reach broker %s:%s: %r %s; retrying",
                               host, port, host, HA_INTERNAL_HINT)
            else:
                self._log_conn("down", "MQTT cannot reach broker %s:%s; retrying", host, port)

        def on_disconnect(_c, _ud, _flags, reason, _props=None):
            self._on_disconnect(host, port, reason)

        def on_message(_c, _ud, msg):
            if msg.topic == birth:
                if msg.payload == b"online":
                    self._need_full.set()
                    self._wake.set()
            elif commands is not None:
                try:
                    commands.handle(self._settings or settings, msg.topic,
                                    msg.payload, bool(msg.retain))
                except Exception:
                    log.exception("MQTT command handling failed")

        client.on_connect = on_connect
        client.on_connect_fail = on_connect_fail
        client.on_disconnect = on_disconnect
        client.on_message = on_message
        self._client, self._sig = client, sig
        self._cache.clear()
        self._conn_logged = None
        client.connect_async(host, port, keepalive=60)
        client.loop_start()

    def _disconnect(self, publish_offline):
        client, settings = self._client, self._settings
        if client is None:
            return
        self._closing = True
        try:
            if publish_offline and self._connected.is_set() and settings:
                info = client.publish(status_topic(settings["node_id"]), OFFLINE,
                                      qos=1, retain=True)
                info.wait_for_publish(timeout=3)
            client.disconnect()
            client.loop_stop()
        except Exception:
            log.debug("error while closing MQTT client", exc_info=True)
        self._client = None
        self._sig = None
        self._connected.clear()
        self._conn_logged = None


# --------------------------------------------------------------------------
# Process-wide singleton
# --------------------------------------------------------------------------

_instance = None
_instance_lock = threading.Lock()


def ensure_started(get_cfg, tz_fn=None, update_fn=None):
    """Start the publisher once per process (no-op if it is already running,
    so repeated calls are harmless)."""
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = Publisher(get_cfg, tz_fn, update_fn)
            atexit.register(_instance.stop)
        _instance.start()
        return _instance


def stop_instance():
    """Stop the process-wide publisher (clean disconnect, publishes offline) and
    forget it, so a later ensure_started builds a fresh one. Used by capture's
    live config reload when the mqtt section changes (RL-26). A no-op when none
    is running."""
    global _instance
    with _instance_lock:
        inst, _instance = _instance, None
    if inst is None:
        return False
    try:
        atexit.unregister(inst.stop)
    except Exception:
        pass
    inst.stop()
    return True
