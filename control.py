"""Runtime control of the capture process (RL-42, RL-6 phase 2).

Capture is the only process that decides intervals, tags and frames, so "record
this now", "pause this camera" and the Home Assistant commands all work by
writing one small state file that capture watches:

    <storage.root>/control.json      the live state (events, paused cameras)
    <storage.root>/control.lock      advisory flock guarding every read-modify-write
    <storage.root>/control_log.jsonl append-only history (pause spans feed availability)

Every writer (web workers, the MQTT command handler, capture itself) goes
through update(): lock, read, apply, write. Readers need no lock because the
file is replaced atomically. Times are UTC epoch seconds.

No Flask and no paho here, so capture, the web app and the publisher can all
import it. Nothing in this module raises on a missing or corrupt file: that
reads as "nothing active" and is replaced by the next write.
"""

import copy
import fcntl
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path

from common import camera_events_enabled

log = logging.getLogger("reolapse.control")

MANUAL_TAG = "manual"
CONTROL_FILE = "control.json"
LOCK_FILE = "control.lock"
LOG_FILE = "control_log.jsonl"
VERSION = 1

# How often capture looks at control.json (its sleep-slice length). Kept equal
# to capture.CONFIG_POLL_SECONDS by a test; defined here so the web app can say
# "waiting for capture" without importing capture.
CAPTURE_POLL_SECONDS = 5
# An event nobody has applied after this many polls plus one capture interval is
# reported as "waiting for capture".
APPLY_GRACE_POLLS = 3

REASON_MAX = 60
_REASON_DROP = re.compile(r"[^A-Za-z0-9 .,:_/-]")
EVENT_ID_RE = re.compile(r"^[0-9a-f]{12}$")
SOURCES = ("web", "mqtt")

# key -> (default, minimum, maximum). Every cap is a setting; the clamp itself
# always applies (a guard is code, not a setting).
SETTINGS = {
    "manual_event_default_minutes": (30, 1, 1440),
    "manual_event_max_minutes": (240, 1, 1440),
    "manual_event_max_active": (5, 1, 50),
    "pause_max_hours": (24, 0, 720),   # 0 = no automatic resume
}

_warned = set()


def _warn_once(key, msg, *args):
    if key not in _warned:
        _warned.add(key)
        log.warning(msg, *args)


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def setting_valid(key, value):
    _default, lo, hi = SETTINGS[key]
    return _is_int(value) and lo <= value <= hi


def settings(cfg):
    """The control.* settings with defaults applied. An invalid value reads as
    its default (validate_config rejects it before it can be saved)."""
    raw = (cfg or {}).get("control")
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for key, (default, _lo, _hi) in SETTINGS.items():
        value = raw.get(key)
        out[key] = value if value is not None and setting_valid(key, value) else default
    clip = raw.get("manual_event_clip")
    out["manual_event_clip"] = clip if isinstance(clip, bool) else True
    # A default longer than the cap can never apply: the cap wins.
    out["manual_event_default_minutes"] = min(out["manual_event_default_minutes"],
                                              out["manual_event_max_minutes"])
    return out


def manual_clip_enabled(cfg):
    return settings(cfg)["manual_event_clip"]


def validate_settings(section):
    """Problems with the optional `control:` config section."""
    if section is None:
        return []
    if not isinstance(section, dict):
        return ["control must be a mapping"]
    problems = []
    for key, (_default, lo, hi) in SETTINGS.items():
        if section.get(key) is not None and not setting_valid(key, section[key]):
            problems.append(f"control.{key} must be a whole number between {lo} and {hi}")
    clip = section.get("manual_event_clip")
    if clip is not None and not isinstance(clip, bool):
        problems.append("control.manual_event_clip must be true or false")
    default, maximum = (section.get(k) for k in ("manual_event_default_minutes",
                                                  "manual_event_max_minutes"))
    default = default if setting_valid("manual_event_default_minutes", default) \
        else SETTINGS["manual_event_default_minutes"][0]
    maximum = maximum if setting_valid("manual_event_max_minutes", maximum) \
        else SETTINGS["manual_event_max_minutes"][0]
    if default > maximum:
        problems.append(f"control.manual_event_default_minutes ({default}) must not be "
                        f"larger than control.manual_event_max_minutes ({maximum})")
    return problems


# --------------------------------------------------------------------------
# Sanitising
# --------------------------------------------------------------------------

def sanitize(text, limit=REASON_MAX):
    """Free text that may reach the page: keep [A-Za-z0-9 .,:_/-], drop the
    rest, collapse whitespace, cap the length. Never carries markup."""
    if not isinstance(text, str):
        return ""
    return _REASON_DROP.sub("", text)[:limit].strip()


# --------------------------------------------------------------------------
# State file
# --------------------------------------------------------------------------

def control_path(cfg):
    return Path(cfg["storage"]["root"]) / CONTROL_FILE


def _empty():
    return {"version": VERSION, "events": [], "paused": {}}


def _norm_event(raw):
    if not isinstance(raw, dict):
        return None
    eid = raw.get("id")
    if not (isinstance(eid, str) and EVENT_ID_RE.match(eid)):
        return None
    started, expires = raw.get("started"), raw.get("expires")
    if not (_is_int(started) and _is_int(expires)):
        return None
    cameras = raw.get("cameras")
    if cameras is not None:
        if not (isinstance(cameras, list) and cameras
                and all(isinstance(c, str) for c in cameras)):
            return None
    applied = raw.get("applied")
    return {"id": eid, "cameras": None if cameras is None else list(cameras),
            "started": started, "expires": expires,
            "source": raw.get("source") if raw.get("source") in SOURCES else "web",
            "reason": sanitize(raw.get("reason")),
            "applied": applied if _is_int(applied) else None}


def _norm_pause(raw):
    if not isinstance(raw, dict) or not _is_int(raw.get("since")):
        return None
    until = raw.get("until")
    return {"since": raw["since"], "until": until if _is_int(until) else None,
            "source": raw.get("source") if raw.get("source") in SOURCES else "web"}


def load(cfg):
    """The normalised state as stored (expired entries included). A missing,
    empty or corrupt file reads as nothing active; never raises."""
    path = control_path(cfg)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty()
    except OSError as exc:
        _warn_once(("read", str(path)), "cannot read %s (%s); treating as no active "
                   "control state", path, exc)
        return _empty()
    if not text.strip():
        return _empty()
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except ValueError:
        _warn_once(("corrupt", str(path)), "%s is corrupt; treating as no active control "
                   "state until the next write replaces it", path)
        return _empty()
    state = _empty()
    for raw in data.get("events") if isinstance(data.get("events"), list) else []:
        event = _norm_event(raw)
        if event:
            state["events"].append(event)
    paused = data.get("paused") if isinstance(data.get("paused"), dict) else {}
    for name, raw in paused.items():
        pause = _norm_pause(raw)
        if isinstance(name, str) and pause:
            state["paused"][name] = pause
    return state


def view(state, now=None):
    """`state` without anything expired. Readers use this, so a stopped capture
    never shows a stale event or pause as active."""
    now = int(time.time() if now is None else now)
    out = _empty()
    out["events"] = [copy.deepcopy(e) for e in state["events"] if e["expires"] > now]
    out["paused"] = {n: dict(p) for n, p in state["paused"].items()
                     if p["until"] is None or p["until"] > now}
    return out


def read(cfg, now=None):
    return view(load(cfg), now)


def needs_housekeeping(state, now=None):
    """True when capture has something to write: an expired entry to drop or a
    live event nobody has applied yet."""
    now = int(time.time() if now is None else now)
    return (any(e["expires"] <= now or e["applied"] is None for e in state["events"])
            or any(p["until"] is not None and p["until"] <= now
                   for p in state["paused"].values()))


def _write_atomic(path, state):
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _expire(state, now):
    """Drop expired entries in place. Returns [(log event dict)] for them."""
    notes = []
    kept = []
    for e in state["events"]:
        if e["expires"] <= now:
            notes.append({"ts": e["expires"], "event": "manual_stop", "source": "expiry",
                          "id": e["id"], "cameras": e["cameras"]})
        else:
            kept.append(e)
    state["events"] = kept
    for name in list(state["paused"]):
        p = state["paused"][name]
        if p["until"] is not None and p["until"] <= now:
            notes.append({"ts": p["until"], "event": "resume", "source": "expiry",
                          "camera": name})
            del state["paused"][name]
    return notes


def _diff_notes(before, after, now, actor):
    """Log lines for what a mutation changed (expiry is logged separately)."""
    notes = []
    b_ids = {e["id"]: e for e in before["events"]}
    a_ids = {e["id"]: e for e in after["events"]}
    for eid, e in a_ids.items():
        if eid not in b_ids:
            notes.append({"ts": e["started"], "event": "manual_start", "source": e["source"],
                          "id": eid, "cameras": e["cameras"]})
    for eid, e in b_ids.items():
        if eid not in a_ids:
            notes.append({"ts": now, "event": "manual_stop", "source": actor,
                          "id": eid, "cameras": e["cameras"]})
    for name, p in after["paused"].items():
        if name not in before["paused"]:
            notes.append({"ts": p["since"], "event": "pause", "source": p["source"],
                          "camera": name})
    for name in before["paused"]:
        if name not in after["paused"]:
            notes.append({"ts": now, "event": "resume", "source": actor, "camera": name})
    return notes


def _append_log(cfg, notes):
    """Best effort: a history line that cannot be written must not undo a
    state change that already happened."""
    if not notes:
        return
    lines = []
    for n in notes:
        cams = n.pop("cameras", "absent")
        base = {k: v for k, v in n.items()}
        if cams == "absent":
            lines.append(base)
        elif cams is None:
            lines.append(dict(base, camera=None))
        else:
            lines.extend(dict(base, camera=c) for c in cams)
    try:
        path = Path(cfg["storage"]["root"]) / LOG_FILE
        with open(path, "a", encoding="utf-8") as f:
            for line in lines:
                f.write(json.dumps(line, sort_keys=True) + "\n")
    except OSError as exc:
        _warn_once(("log", "write"), "cannot append to %s: %s", LOG_FILE, exc)


def update(cfg, fn, now=None, actor="web"):
    """Lock, read, apply `fn(state)` (mutating it in place), write if anything
    changed. Expired entries are dropped first. Returns fn's return value.

    `actor` names who is asking, for the history of removals ("web", "mqtt",
    "capture"). Raises OSError when the lock or the write fails: capture
    wraps its calls, the web routes answer with a fixed phrase."""
    now = int(time.time() if now is None else now)
    root = Path(cfg["storage"]["root"])
    root.mkdir(parents=True, exist_ok=True)
    path = control_path(cfg)
    with open(root / LOCK_FILE, "a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            before = load(cfg)
            state = copy.deepcopy(before)
            notes = _expire(state, now)
            expired_state = copy.deepcopy(state)
            result = fn(state)
            notes += _diff_notes(expired_state, state, now, actor)
            if state != before:
                _write_atomic(path, state)
                _append_log(cfg, notes)
            return result
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


# --------------------------------------------------------------------------
# Operations (shared by the web routes, the MQTT handler and capture)
# --------------------------------------------------------------------------

def camera_names(cfg):
    return [c.get("name") for c in (cfg.get("cameras") or []) if isinstance(c, dict)]


def start_event(cfg, cameras, minutes=None, source="web", reason="", now=None):
    """Start a manual event. `cameras` is "all" or a list of camera names.

    Returns {"ok": True, "event", "clamped", "skipped"} or {"ok": False,
    "code"} with code one of bad_minutes, bad_cameras, unknown_camera,
    no_eligible_camera, too_many_active. `skipped` lists named cameras that
    ignore events (events_enabled: false) and so are not affected."""
    now = int(time.time() if now is None else now)
    conf = settings(cfg)
    if minutes is None:
        minutes = conf["manual_event_default_minutes"]
    if not _is_int(minutes) or minutes < 1:
        return {"ok": False, "code": "bad_minutes"}
    clamped = minutes > conf["manual_event_max_minutes"]
    minutes = min(minutes, conf["manual_event_max_minutes"])

    by_name = {c["name"]: c for c in (cfg.get("cameras") or [])
               if isinstance(c, dict) and c.get("name")}
    if cameras == "all":
        wanted, stored = list(by_name), None
    elif isinstance(cameras, list) and cameras and all(isinstance(c, str) for c in cameras):
        wanted, stored = list(dict.fromkeys(cameras)), None
        if any(c not in by_name for c in wanted):
            return {"ok": False, "code": "unknown_camera"}
    else:
        return {"ok": False, "code": "bad_cameras"}
    eligible = [c for c in wanted if camera_events_enabled(cfg, by_name[c])]
    skipped = [c for c in wanted if c not in eligible]
    if not eligible:
        return {"ok": False, "code": "no_eligible_camera", "skipped": skipped}
    if cameras != "all":
        stored = eligible
    event = {"id": secrets.token_hex(6), "cameras": stored, "started": now,
             "expires": now + minutes * 60,
             "source": source if source in SOURCES else "web",
             "reason": sanitize(reason), "applied": None}

    def apply(state):
        if len(state["events"]) >= conf["manual_event_max_active"]:
            return {"ok": False, "code": "too_many_active"}
        state["events"].append(event)
        return {"ok": True, "event": dict(event), "clamped": clamped, "skipped": skipped}

    return update(cfg, apply, now, actor=source)


def stop_events(cfg, event_id=None, source="web", now=None):
    """Stop one event (by id) or all of them. Returns how many were stopped."""
    def apply(state):
        keep = [e for e in state["events"] if event_id is not None and e["id"] != event_id]
        stopped = len(state["events"]) - len(keep)
        state["events"] = keep
        return stopped
    return update(cfg, apply, now, actor=source)


def pause_camera(cfg, camera, minutes=None, source="web", now=None):
    """Pause one camera. With no `minutes` the pause lasts control.pause_max_hours
    (0 = until resumed); a longer request is clamped to that setting."""
    now = int(time.time() if now is None else now)
    if camera not in camera_names(cfg):
        return {"ok": False, "code": "unknown_camera"}
    if minutes is not None and (not _is_int(minutes) or minutes < 1):
        return {"ok": False, "code": "bad_minutes"}
    cap_hours = settings(cfg)["pause_max_hours"]
    clamped = False
    if cap_hours:
        cap_minutes = cap_hours * 60
        if minutes is None or minutes > cap_minutes:
            clamped = minutes is not None
            minutes = cap_minutes
    until = None if minutes is None else now + minutes * 60

    def apply(state):
        existing = state["paused"].get(camera)
        if existing is None:
            state["paused"][camera] = {"since": now, "until": until,
                                       "source": source if source in SOURCES else "web"}
        else:
            existing["until"] = until     # pausing again just moves the end
        return {"ok": True, "until": until, "clamped": clamped}

    return update(cfg, apply, now, actor=source)


def resume_camera(cfg, camera, source="web", now=None):
    def apply(state):
        return state["paused"].pop(camera, None) is not None
    return update(cfg, apply, now, actor=source)


def mark_applied(cfg, ids, now=None):
    """Capture's acknowledgement: stamp `applied` on events it has merged."""
    now = int(time.time() if now is None else now)
    ids = set(ids)

    def apply(state):
        for e in state["events"]:
            if e["id"] in ids and e["applied"] is None:
                e["applied"] = now
    return update(cfg, apply, now, actor="capture")


# --------------------------------------------------------------------------
# Derived views
# --------------------------------------------------------------------------

def covered_cameras(cfg, events):
    """Camera names covered by `events` (None = every camera), limited to
    cameras that take part in events."""
    cams = {c["name"]: c for c in (cfg.get("cameras") or []) if isinstance(c, dict) and c.get("name")}
    out = set()
    for e in events:
        names = list(cams) if e["cameras"] is None else e["cameras"]
        out.update(n for n in names if n in cams and camera_events_enabled(cfg, cams[n]))
    return out


def event_scope(events):
    """What the conditions log records for `manual`: None when some event
    covers every camera, else the sorted union of the named cameras."""
    if not events or any(e["cameras"] is None for e in events):
        return None
    return sorted({c for e in events for c in e["cameras"]})


def paused_cameras(cfg, now=None):
    return set(read(cfg, now)["paused"])


def event_state(event, now, interval_hint, capture_seen=True):
    """"active" once capture has applied it, else "starting", or "waiting"
    when it has not within the grace (3 polls + one capture interval)."""
    if event["applied"] is not None:
        return "active"
    grace = APPLY_GRACE_POLLS * CAPTURE_POLL_SECONDS + max(0, interval_hint)
    if not capture_seen or now - event["started"] > grace:
        return "waiting"
    return "starting"


def pause_epoch_spans(cfg, camera, now=None):
    """[(start, end)] epoch seconds during which `camera` was paused, built from
    control_log.jsonl plus the live state. A pause still running ends at its
    scheduled resume or at `now`."""
    now = int(time.time() if now is None else now)
    events = []
    try:
        with open(Path(cfg["storage"]["root"]) / LOG_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    n = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(n, dict) and n.get("camera") == camera and _is_int(n.get("ts"))
                        and n.get("event") in ("pause", "resume")):
                    events.append((n["ts"], n["event"]))
    except OSError:
        pass
    events.sort()
    live = load(cfg)["paused"].get(camera)
    spans, open_since = [], None
    for ts, kind in events:
        if kind == "pause" and open_since is None:
            open_since = ts
        elif kind == "resume" and open_since is not None:
            spans.append((open_since, ts))
            open_since = None
    if live is not None:
        # Still paused: the span runs to its resume time, or to now. An open
        # pause the state file no longer holds is dropped (nothing confirms it).
        live_end = min(live["until"], now) if live["until"] is not None else now
        if open_since is not None:
            spans.append((open_since, live_end))
        elif not any(s <= live["since"] < e for s, e in spans):
            spans.append((live["since"], live_end))   # log lost: trust the state
    return spans


def pause_spans(cfg, camera, start, end, tz=None, now=None):
    """Spans [(naive local start, end)] during which `camera` was paused,
    clipped to [start, end). `start`/`end` are naive datetimes in the capture
    timezone."""
    import datetime as dt

    def local(epoch):
        return dt.datetime.fromtimestamp(epoch, tz).replace(tzinfo=None)

    out = []
    for s, e in pause_epoch_spans(cfg, camera, now):
        lo, hi = max(local(s), start), min(local(e), end)
        if hi > lo:
            out.append((lo, hi))
    return out
