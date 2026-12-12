"""Shared config loading and storage-path helpers for the timelapse scripts.

Secrets never live in config.yaml. Any ${VAR} in the config is substituted
from the environment at load time, and a .env file next to this module is
loaded first (without overriding real environment variables, so Docker /
systemd values win). See config.example.yaml and .env.example.
"""

import contextlib
import getpass
import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

try:
    from dotenv import load_dotenv
except ImportError:  # dotenv is optional if you set env vars another way
    def load_dotenv(*_args, **_kwargs):
        return False

try:
    import fcntl
except ImportError:  # Windows: no advisory locks, so config locking is a no-op
    fcntl = None

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - zoneinfo is stdlib on 3.9+
    ZoneInfo = None

APP_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = APP_ROOT / "config.yaml"


def tzinfo_for(tzname):
    """A tzinfo for an IANA name (e.g. 'America/Chicago'), or None if the name
    is empty/unknown or zoneinfo/tzdata is unavailable — in which case callers
    fall back to host-local time. Never raises."""
    if not tzname or ZoneInfo is None:
        return None
    try:
        return ZoneInfo(str(tzname).strip())
    except Exception:
        return None


def local_now(tz=None):
    """Current time. With a tzinfo, an aware datetime in that zone; otherwise
    host-local naive time (the original, pre-timezone-config behavior). Using a
    configured zone means a misconfigured host clock can't shift capture days."""
    return datetime.now(tz) if tz is not None else datetime.now()


def local_today(tz=None):
    return local_now(tz).date()


def app_version():
    """The release version from the VERSION file, or 'unknown' if it's missing
    (e.g. a partial copy). Used for logging and the web UI's version display."""
    try:
        return (APP_ROOT / "VERSION").read_text(encoding="utf-8").strip() or "unknown"
    except OSError:
        return "unknown"


APP_VERSION = app_version()

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _interpolate(value):
    """Recursively replace ${VAR} in strings with environment values."""
    if isinstance(value, dict):
        return {k: _interpolate(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_interpolate(v) for v in value]
    if isinstance(value, str):
        def repl(match):
            name = match.group(1)
            if name not in os.environ:
                raise SystemExit(
                    f"Config references ${{{name}}} but that variable is not set.\n"
                    f"Add it to your .env file (see .env.example) or export it."
                )
            return os.environ[name]
        return _ENV_PATTERN.sub(repl, value)
    return value


@contextlib.contextmanager
def locked_config_file(path, mode="r"):
    """Open config.yaml holding an advisory flock for the duration.

    The web app rewrites config.yaml IN PLACE (a temp file plus rename is
    impossible: the service can't create files next to it, and a rename would
    also reset the admin:reolapse 0660 ownership). An in-place write can be
    observed half-done by another process, so writers take LOCK_EX and every
    reader (load_config here, and the web app's raw reads) takes LOCK_SH.
    Advisory only: an editor that ignores flock can still race, same as before.
    Without fcntl (Windows) the lock is a no-op.
    """
    exclusive = mode != "r"
    with open(path, mode, encoding="utf-8") as f:
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield f
        finally:
            if fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def config_signature(path):
    """(mtime_ns, size, inode) of config.yaml, or None if it can't be stat'd.
    Cheap enough to take on every request; an in-place rewrite always changes
    mtime_ns, and an editor's rename-over changes the inode. Shared by the web
    app's reload and capture's (RL-26) so the two agree on what "changed" means."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def read_config_text(path):
    """config.yaml's text, read under a shared lock (see locked_config_file)."""
    with locked_config_file(path) as f:
        return f.read()


def write_config_text(path, text):
    """Replace config.yaml's contents in place under an exclusive lock.

    Truncate-then-write (not rename, see locked_config_file), then fsync so a
    crash right after a save doesn't leave an empty file. Callers render `text`
    first, so a serialisation error can't leave the file truncated.
    """
    path = Path(path)
    # r+ keeps the inode (and so the ownership/mode); only a missing file is
    # created fresh, which the sandboxed service can't do anyway.
    mode = "r+" if path.exists() else "w"
    with locked_config_file(path, mode) as f:
        f.truncate(0)
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


# Optional `webapp:` settings: key -> (default, min, max). One table so
# validate_config, the Gunicorn conf and the live login/session code agree.
WEBAPP_SETTINGS = {
    "workers": (2, 1, 16),                    # web restart
    "threads": (8, 1, 64),                    # web restart
    "session_hours": (12, 1, 720),            # new logins
    "login_max_failures": (10, 1, 100),       # live
    "login_window_seconds": (300, 30, 86400),  # live
    # Home "Needs attention" thresholds (RL-28). Served to the page in
    # /api/availability; cross-checked in config_validation (warn < disk_pct).
    "attention_offline_intervals": (3, 1, 100),  # live: missed capture intervals
    "attention_gap_minutes": (30, 5, 1440),      # live: capture gap in minutes
    "attention_disk_pct": (90, 51, 99),          # live: disk-full banner
    "attention_disk_warn_pct": (80, 50, 98),     # live: storage tile warning tone (< disk_pct)
}


def webapp_setting_valid(key, value):
    _default, lo, hi = WEBAPP_SETTINGS[key]
    return isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi


def webapp_setting(cfg, key):
    """A `webapp:` setting, or its default when absent or out of range. Never
    raises: a hand-edit that validate_config would have rejected must not take
    the web app (or its lockout guard) down, and the guard can never be turned
    off because every minimum is at least 1."""
    web = (cfg or {}).get("webapp")
    value = web.get(key) if isinstance(web, dict) else None
    return value if webapp_setting_valid(key, value) else WEBAPP_SETTINGS[key][0]


def webapp_autoplay(cfg):
    """`webapp.autoplay`: start the newest video as soon as a video view opens.
    A boolean, default False; anything else (absent, a string, a number) reads as
    False and never raises. Kept apart from WEBAPP_SETTINGS, which is whole
    numbers with ranges."""
    web = (cfg or {}).get("webapp")
    return web.get("autoplay") is True if isinstance(web, dict) else False


class ConfigInvalid(Exception):
    """config.yaml parsed but failed the `validate` callback given to load_config."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def load_config(config_path=None, validate=None):
    """Load config.yaml under the shared lock, interpolate ${VAR}s, resolve the
    storage root. `validate`, when given, is called with the RAW parsed YAML
    (before ${VAR} interpolation, which is what validate_config expects: a
    camera password must still read as a reference, not as the secret) and
    returns a list of problems; any problem raises ConfigInvalid. Capture's
    live reload uses it; every other caller leaves it None."""
    load_dotenv(APP_ROOT / ".env", override=False)

    config_path = Path(config_path or DEFAULT_CONFIG).resolve()
    if not config_path.exists():
        raise SystemExit(
            f"Config file not found: {config_path}\n"
            "Copy config.example.yaml to config.yaml and edit it first."
        )
    with locked_config_file(config_path) as f:
        cfg = yaml.safe_load(f)

    if validate is not None:
        problems = validate(cfg)
        if problems:
            raise ConfigInvalid(problems)

    cfg = _interpolate(cfg)

    root = Path(cfg["storage"]["root"])
    if not root.is_absolute():
        root = (config_path.parent / root).resolve()
    cfg["storage"]["root"] = root
    return cfg


CAPTURE_CONFIG_NAME = "capture_config.json"


def capture_config_path(cfg) -> Path:
    return Path(cfg["storage"]["root"]) / CAPTURE_CONFIG_NAME


def write_capture_config(cfg, signature, changed_sections, event="reload",
                         storage_root_pending_restart=False, when=None):
    """Record which config.yaml capture is running on (RL-26), so the web app
    can say when a save was picked up instead of guessing. Written atomically
    (temp file + rename in the same directory) so a reader never sees half a
    file. `cfg` is capture's RUNNING config, so the file lives under the root
    capture is actually using. Never raises: a status file must not stop
    capture; returns whether it was written."""
    path = capture_config_path(cfg)
    when = when or datetime.now().astimezone()
    payload = {
        "event": event,                       # "startup" or "reload"
        "signature": list(signature) if signature else None,
        "loaded_at": when.isoformat(timespec="seconds"),
        "changed_sections": sorted(changed_sections),
        "storage_root_pending_restart": bool(storage_root_pending_restart),
    }
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError as exc:
        logging.getLogger("reolapse.storage").warning(
            "could not write %s: %s", path, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def read_capture_config(cfg):
    """The dict write_capture_config last wrote under cfg's storage root, or
    None when capture has not written one (older capture, not started yet) or
    the file is unreadable. The web app's reader for RL-21 Phase 3."""
    try:
        data = json.loads(capture_config_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def check_storage_writable(root, log=None):
    """Whether this process can create and delete a file in `root`.

    The services run as a dedicated user inside a systemd sandbox that only
    allows writes to the storage root it was installed with. Changing
    storage.root afterwards without re-running upgrade.sh leaves the new path
    read-only to the service, which otherwise shows up much later as a pile of
    unrelated write errors. Creates the directory if it is missing. Returns
    True when writable; otherwise logs one ERROR naming the path and the user
    and returns False. Never raises.
    """
    log = log or logging.getLogger("reolapse.storage")
    root = Path(root)
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / f".reolapse-write-test-{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError as exc:
        try:
            user = getpass.getuser()
        except Exception:
            user = f"uid {os.geteuid()}" if hasattr(os, "geteuid") else "unknown"
        log.error("storage.root %s is not writable by user %s (%s). If you changed "
                  "storage.root, re-run upgrade.sh so the service is allowed to write there.",
                  root, user, exc)
        return False


DAYLIGHT_KEYS = ("enabled", "mode", "buffer_minutes")


def camera_daylight_config(cfg, cam) -> dict:
    """A camera's effective daylight window settings.

    Each key falls back to the global capture.daylight_window independently, so
    a camera can flip just the mode and inherit the buffer. A camera may also
    enable its own window while the global one is off (the "one night camera in
    an otherwise daytime setup" case) — the two are resolved separately.
    Always returns a fresh dict; callers must never alias the global config.
    """
    merged = dict((cfg.get("capture") or {}).get("daylight_window") or {})
    for key, value in ((cam.get("daylight_window") or {}).items()):
        if key in DAYLIGHT_KEYS and value is not None:
            merged[key] = value
    return merged


def camera_interval_seconds(cfg, cam, minimum=10) -> int:
    """A camera's capture interval, falling back to the global one.

    Lets a night camera poll less often than the daytime ones, so covering the
    dark hours doesn't double what the setup writes to disk.
    """
    value = cam.get("interval_seconds")
    if value is None:
        value = (cfg.get("capture") or {}).get("interval_seconds")
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = minimum
    return max(minimum, value)


def camera_events_enabled(cfg, cam) -> bool:
    """Whether a camera participates in weather/lunar events at all.

    False means it ignores them entirely: it holds its own interval through a
    burst instead of speeding up, and no event videos are built from its
    frames. That's the right setting for a camera the weather isn't visible
    from — indoors, a doorway, a tight framing — where burst frames are just
    disk and an event clip is a video of nothing happening.

    Defaults to True; omit the key to participate normally. Takes cfg for
    signature symmetry with the other per-camera helpers (there's no global
    counterpart to fall back to — events are configured under `events`).
    """
    value = cam.get("events_enabled")
    return True if value is None else bool(value)


def camera_include_events_in_daily(cfg, cam) -> bool:
    """Whether a camera's event-burst frames go into its daily video.

    During a storm/snow burst, capture drops to events.burst_interval_seconds
    and those minutes land in the same day folder as everything else, so the
    daily video crawls through the storm at a fraction of its normal pace.
    False (the default) leaves those minutes out of the daily .mp4 only — the
    event clip, the yearly frame archive, and the frames on disk are untouched.

    Per-camera value wins when present; otherwise falls back to the global
    daily_video.include_events, same shape as camera_interval_seconds.
    """
    value = cam.get("include_events_in_daily")
    if value is None:
        value = (cfg.get("daily_video") or {}).get("include_events")
    return bool(value)


DEFAULT_EVENT_MIN_SECONDS = 5
DEFAULT_EVENT_GAP_MINUTES = 20


def event_min_frames(cfg) -> int:
    """Floor an event clip gets padded up to, resolved from
    events_video.min_seconds x events_video.fps. Every tagged span still gets
    a clip — a short one is padded with extra frames from around the event,
    never skipped for being brief. min_frames is the pre-0.4 key and still
    wins if min_seconds is absent, so an existing config.yaml keeps behaving
    exactly as it did.
    """
    ev = cfg.get("events_video") or {}
    fps = ev.get("fps", 30)
    try:
        fps = float(fps)
    except (TypeError, ValueError):
        fps = 30.0
    fps = max(1.0, fps)

    min_seconds = ev.get("min_seconds")
    if min_seconds is not None:
        try:
            frames = math.ceil(float(min_seconds) * fps)
        except (TypeError, ValueError):
            frames = math.ceil(DEFAULT_EVENT_MIN_SECONDS * fps)
        return max(1, frames)

    min_frames = ev.get("min_frames")
    if min_frames is not None:
        try:
            return max(1, int(min_frames))
        except (TypeError, ValueError):
            pass

    return max(1, math.ceil(DEFAULT_EVENT_MIN_SECONDS * fps))


def event_gap_minutes(cfg, tag) -> float:
    """Minutes of quiet that still count as one event for `tag`.

    Both the event-clip builder and the daily-video exclusion filter
    reconstruct spans through tag_spans, so they must agree per tag or a
    frame can be excluded from the daily video without a clip existing (or
    vice versa). Resolving here, once, is what makes that structural.
    """
    ev = cfg.get("events_video") or {}
    by_tag = ev.get("gap_minutes_by_tag") or {}

    value = by_tag.get(tag) if isinstance(by_tag, dict) else None
    if value is None:
        value = ev.get("gap_minutes")

    try:
        value = float(value)
    except (TypeError, ValueError):
        return float(DEFAULT_EVENT_GAP_MINUTES)
    return max(0.0, value)


def capture_misses_path(cfg) -> Path:
    return cfg["storage"]["root"] / "capture_misses.jsonl"


def classify_capture_failure(exc) -> str:
    """Coarse reason for a failed snapshot, for availability reporting.

    Worth separating because they mean very different things: a camera that
    lost power and a disk that filled up both produce a missing frame, and
    treating them alike turns "the disk is full" into "all three cameras went
    offline at once" -- which sends you looking in entirely the wrong place.
    """
    mro = {c.__name__ for c in type(exc).__mro__}
    module = type(exc).__module__ or ""
    if "Timeout" in mro:
        return "timeout"
    if "ConnectionError" in mro or "NewConnectionError" in mro:
        return "unreachable"
    if "HTTPError" in mro:
        return "http_error"
    if isinstance(exc, RuntimeError):
        return "bad_response"   # HTTP 200 carrying a JSON error, not a JPEG
    # Order matters below this line: requests' exceptions subclass OSError, so
    # anything from the HTTP stack has to be claimed above or it lands in
    # write_failed and reads as a disk problem.
    if module.split(".")[0] in ("requests", "urllib3", "http", "socket", "ssl"):
        return "unreachable"
    if isinstance(exc, OSError):
        return "write_failed"   # genuine local I/O, e.g. ENOSPC on the frame
    return "error"


def record_capture_miss(cfg, camera, reason, detail=None, when=None):
    """Append one missed capture to a rolling JSONL.

    A failed snapshot was previously only log.error'd, so a camera that lost
    power left no durable trace -- and the journal is exactly what stops being
    reliable during an incident. Best-effort: recording a miss must never be
    able to turn into a second failure.
    """
    try:
        path = capture_misses_path(cfg)
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": (when or datetime.now()).strftime("%Y-%m-%d %H:%M:%S"),
                 "camera": camera, "reason": reason}
        if detail:
            entry["detail"] = str(detail)[:300]
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def read_capture_misses(cfg, on_date=None):
    """Recorded misses, optionally limited to one local date. Unparseable lines
    are skipped -- an interrupted append must not cost the whole file."""
    path = capture_misses_path(cfg)
    if not path.exists():
        return []
    out = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    prefix = on_date.isoformat() if on_date else None
    for line in lines:
        if not line.strip():
            continue
        if prefix and prefix not in line:
            continue          # cheap pre-filter before paying for json
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if prefix and not str(entry.get("ts", "")).startswith(prefix):
            continue
        out.append(entry)
    return out


def probe_frame_count(path):
    """Frames actually present in an encoded video, or None if ffprobe is
    missing or the container doesn't report a count. Reads the container index
    instead of decoding, so it is effectively free.

    Shared by the build (which verifies its own output before publishing it)
    and by snapshot pruning (which refuses to delete frames behind a video
    that never finished encoding).
    """
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=nb_frames", "-of", "csv=p=0", str(path)],
            check=True, capture_output=True, text=True).stdout.strip()
        return int(out)
    except (subprocess.CalledProcessError, OSError, ValueError):
        return None


def build_status_path(cfg) -> Path:
    return cfg["storage"]["root"] / "build_status.json"


# storage.build_lock_wait_minutes: how long an automatic build (--wait) polls
# for the build lock before giving up. (default, min, max), whole minutes.
BUILD_LOCK_WAIT_MINUTES = (360, 1, 1440)


def build_lock_wait_minutes_valid(value):
    _default, lo, hi = BUILD_LOCK_WAIT_MINUTES
    return isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi


def build_lock_wait_minutes(cfg, warn=None):
    """storage.build_lock_wait_minutes, or its default when absent or invalid.
    Never raises: a hand-edit that validate_config would have rejected must not
    stop a build. `warn(msg)` is called once for a present-but-bad value."""
    storage = (cfg or {}).get("storage")
    value = storage.get("build_lock_wait_minutes") if isinstance(storage, dict) else None
    if value is None or build_lock_wait_minutes_valid(value):
        return BUILD_LOCK_WAIT_MINUTES[0] if value is None else value
    if warn:
        warn(f"storage.build_lock_wait_minutes={value!r} is not a whole number of "
             f"minutes between {BUILD_LOCK_WAIT_MINUTES[1]} and "
             f"{BUILD_LOCK_WAIT_MINUTES[2]}; using {BUILD_LOCK_WAIT_MINUTES[0]}")
    return BUILD_LOCK_WAIT_MINUTES[0]


# storage.sprite_detail: how the hover-preview sprite is read. "fast" decodes
# only the keyframes (about 4 s for a long daily on a 2-core host), "exact"
# decodes every frame (about 2 min for the same video).
SPRITE_DETAILS = ("fast", "exact")
DEFAULT_SPRITE_DETAIL = "fast"


def sprite_detail(cfg, warn=None):
    """storage.sprite_detail, or "fast" when absent or unknown. Never raises: a
    hand-edit that validate_config would have rejected must not stop a build.
    `warn(msg)` is called once for a present-but-unknown value."""
    storage = (cfg or {}).get("storage")
    value = storage.get("sprite_detail") if isinstance(storage, dict) else None
    if value is None:
        return DEFAULT_SPRITE_DETAIL
    if isinstance(value, str) and value in SPRITE_DETAILS:
        return value
    if warn:
        warn(f"storage.sprite_detail={value!r} is not one of "
             f"{', '.join(SPRITE_DETAILS)}; using {DEFAULT_SPRITE_DETAIL}")
    return DEFAULT_SPRITE_DETAIL


# daily_video.retry_attempts / retry_per_night (RL-30): how often the nightly
# maintenance retries a camera-day that has frames but no daily video, and how
# many such retries one maintenance run may start. (default, min, max).
DAILY_RETRY_ATTEMPTS = (3, 1, 10)
DAILY_RETRY_PER_NIGHT = (1, 1, 10)


def _daily_video_int(cfg, key, spec, warn=None):
    value_cfg = (cfg or {}).get("daily_video")
    value = value_cfg.get(key) if isinstance(value_cfg, dict) else None
    default, lo, hi = spec
    if value is None:
        return default
    if isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi:
        return value
    if warn:
        warn(f"daily_video.{key}={value!r} is not a whole number between {lo} and {hi}; "
             f"using {default}")
    return default


def daily_retry_attempts_valid(value):
    _default, lo, hi = DAILY_RETRY_ATTEMPTS
    return isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi


def daily_retry_per_night_valid(value):
    _default, lo, hi = DAILY_RETRY_PER_NIGHT
    return isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi


def daily_retry_attempts(cfg, warn=None):
    """daily_video.retry_attempts, or its default when absent or invalid."""
    return _daily_video_int(cfg, "retry_attempts", DAILY_RETRY_ATTEMPTS, warn)


def daily_retry_per_night(cfg, warn=None):
    """daily_video.retry_per_night, or its default when absent or invalid."""
    return _daily_video_int(cfg, "retry_per_night", DAILY_RETRY_PER_NIGHT, warn)


# Written into a snapshot day folder once its yearly frames are archived for a
# day that is past daily-video retention (RL-30). It lets capture prune a day
# that will never have a daily video; it leaves with the folder.
YEARLY_ARCHIVED_MARKER = ".yearly-archived"
# Written into a snapshot day folder when its daily video is deleted from the
# Videos page while the frames are still on disk: the nightly retry must not
# rebuild a video someone deleted, and capture may prune the frames on schedule.
VIDEO_DELETED_MARKER = ".video-deleted"
# Either marker means "this day will have no daily video, by design".
NO_VIDEO_MARKERS = (YEARLY_ARCHIVED_MARKER, VIDEO_DELETED_MARKER)
DAILY_RETRIES_FILE = "daily_retries.json"


def daily_retries_path(cfg) -> Path:
    return cfg["storage"]["root"] / DAILY_RETRIES_FILE


def read_daily_retries(cfg):
    """{"<cam>/<date>": attempts}. Best-effort: a missing or unreadable file, or a
    bad entry, reads as no attempts (never raises)."""
    try:
        data = json.loads(daily_retries_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items()
            if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0}


def write_daily_retries(cfg, counts):
    """Write the attempts file through a temp file + os.replace, so a reader (or a
    process killed mid-write) never sees half of it."""
    path = daily_retries_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(counts, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


# A queued "remake every hover preview tonight" request: a small JSON file the
# web app writes and the nightly maintenance step consumes.
SPRITE_REDO_REQUEST = "sprite_redo.request"


def sprite_redo_request_path(cfg) -> Path:
    return cfg["storage"]["root"] / SPRITE_REDO_REQUEST


def read_sprite_redo_request(cfg):
    """{"queued": False} when no request file exists, else {"queued": True,
    "requested_at": ISO text or None, "camera": name or None}. A file that
    exists but cannot be parsed still counts as queued (for every camera)."""
    path = sprite_redo_request_path(cfg)
    if not path.is_file():
        return {"queued": False}
    requested_at = camera = None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            if isinstance(data.get("requested_at"), str):
                requested_at = data["requested_at"]
            if isinstance(data.get("camera"), str) and data["camera"]:
                camera = data["camera"]
    except (OSError, ValueError):
        pass
    return {"queued": True, "requested_at": requested_at, "camera": camera}


def write_sprite_redo_request(cfg, camera=None, now=None):
    """Queue the redo: tmp file + os.replace, so a reader never sees half of it."""
    path = sprite_redo_request_path(cfg)
    stamp = (now or datetime.now(timezone.utc)).replace(microsecond=0).isoformat()
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps({"v": 1, "requested_at": stamp, "camera": camera}),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def clear_sprite_redo_request(cfg):
    sprite_redo_request_path(cfg).unlink(missing_ok=True)


def read_build_status(cfg, stale_seconds=3 * 3600) -> dict:
    """Current video-build status, written by build_timelapse and read by the
    web UI (they share the data dir). Returns {"state": "idle"} if nothing has
    run, and treats a stalled "running" status as idle so a build killed
    mid-run (no clean exit) doesn't leave the UI stuck.

    Staleness is measured from the heartbeat the build refreshes as each camera
    finishes, not from when it started. Timing out on start time meant a build
    vanished from the UI after an hour -- and a full build routinely runs
    longer than that, so the indicator went dark for exactly the long builds
    worth watching. Status files written before heartbeats existed have none;
    fall back to their start time so they still expire.
    """
    try:
        data = json.loads(build_status_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": "idle"}
    if data.get("state") == "running":
        last_seen = data.get("heartbeat_epoch") or data.get("started_epoch", 0)
        if time.time() - last_seen > stale_seconds:
            return {"state": "idle", "last": data.get("last")}
    return data


# --- Build history (RL-24) ---------------------------------------------------
# One line per finished build, appended by build_timelapse.py (which holds the
# build lock, so there is one writer) and read by the web app's GET /api/builds.
# Lines older than storage.build_history_days are dropped on write, and reads
# ignore them at once. (default, min, max), whole days.
BUILD_HISTORY_DAYS = (90, 7, 3650)


def build_history_days_valid(value):
    _default, lo, hi = BUILD_HISTORY_DAYS
    return isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi


def build_history_days(cfg, warn=None):
    """storage.build_history_days, or its default when absent or invalid. Never
    raises: a hand-edit that validate_config would have rejected must not stop
    a build. `warn(msg)` is called once for a present-but-bad value."""
    storage = (cfg or {}).get("storage")
    value = storage.get("build_history_days") if isinstance(storage, dict) else None
    if value is None or build_history_days_valid(value):
        return BUILD_HISTORY_DAYS[0] if value is None else value
    if warn:
        warn(f"storage.build_history_days={value!r} is not a whole number of "
             f"days between {BUILD_HISTORY_DAYS[1]} and {BUILD_HISTORY_DAYS[2]}; "
             f"using {BUILD_HISTORY_DAYS[0]}")
    return BUILD_HISTORY_DAYS[0]


BUILD_HISTORY_KINDS = ("daily", "yearly", "event")
# The only reasons a history line can carry. The file is served to anyone who
# can reach the web app, so exception text never goes in it (it can quote paths
# and camera hosts); the full detail stays in the service log.
BUILD_REASONS = {
    "cameras_failed": "One or more cameras failed to build",
    "interrupted": "The build stopped before it finished",
    "events_failed": "Event clips failed to build",
    "failed": "The build failed",
    "retry_failed": "A retry of a missed daily build failed",
}


def build_history_path(cfg) -> Path:
    return cfg["storage"]["root"] / "build_history.jsonl"


def _history_time(value):
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def read_build_history(cfg, days=None, now=None):
    """History lines, newest first, optionally only the last `days` days.
    Unparseable lines are skipped: an interrupted append must not cost the file."""
    try:
        text = build_history_path(cfg).read_text(encoding="utf-8")
    except OSError:
        return []
    cutoff = None
    if days is not None:
        cutoff = (now or datetime.now()) - timedelta(days=days)
    out = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        finished = _history_time(entry.get("finished_at"))
        if finished is None or (cutoff is not None and finished < cutoff):
            continue
        out.append(entry)
    out.sort(key=lambda e: e["finished_at"], reverse=True)
    return out


def record_build_history(cfg, kind, label, cameras, ok, seconds, reason_key=None, now=None, retry=False):
    """Append one finished build and prune lines past storage.build_history_days.

    `reason_key` is a key of BUILD_REASONS (anything else becomes "failed"); a
    successful build carries an empty reason. The file is rewritten through a
    temp file and os.replace, so a reader never sees half of it.
    """
    now = now or datetime.now()
    entry = {
        "kind": kind if kind in BUILD_HISTORY_KINDS else "daily",
        "label": str(label),
        "cameras": [str(c) for c in cameras or []],
        "ok": bool(ok),
        "seconds": round(float(seconds), 1),
        "finished_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "reason": "" if ok else BUILD_REASONS.get(reason_key, BUILD_REASONS["failed"]),
    }
    if retry:        # a retry of an older day's missed build (RL-36 attributes it to the night it ran in)
        entry["retry"] = True
    path = build_history_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    days = build_history_days(cfg, warn=logging.getLogger("timelapse").warning)
    keep = [json.dumps(e) for e in reversed(read_build_history(cfg, days, now))]
    keep.append(json.dumps(entry))
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()
    return entry


# --- MP4 duration (RL-24) ----------------------------------------------------
_MP4_DURATION_CACHE = {}
_MP4_CACHE_MAX = 4096


def _mp4_duration_uncached(path):
    """Seconds from the movie header (moov/mvhd), read in pure Python: walk the
    top-level boxes by size (seeking over mdat), then the boxes inside moov.
    None for anything that is not a complete MP4 with a usable header."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end = f.tell()

        def boxes(start, stop):
            pos = start
            for _ in range(256):
                if pos + 8 > stop:
                    return
                f.seek(pos)
                head = f.read(8)
                if len(head) < 8:
                    return
                size = int.from_bytes(head[:4], "big")
                kind = head[4:8]
                header = 8
                if size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        return
                    size = int.from_bytes(ext, "big")
                    header = 16
                elif size == 0:
                    size = stop - pos
                if size < header or pos + size > stop:
                    return              # truncated or nonsense: stop here
                yield kind, pos + header, pos + size
                pos += size

        for kind, body, box_end in boxes(0, end):
            if kind != b"moov":
                continue
            for inner, inner_body, inner_end in boxes(body, box_end):
                if inner != b"mvhd":
                    continue
                f.seek(inner_body)
                version = f.read(1)
                f.read(3)               # flags
                if version == b"\x01":
                    raw = f.read(28)    # created, modified (8 each), timescale, duration (8)
                    if len(raw) < 28:
                        return None
                    timescale = int.from_bytes(raw[16:20], "big")
                    duration = int.from_bytes(raw[20:28], "big")
                elif version == b"\x00":
                    raw = f.read(16)    # created, modified, timescale, duration (4 each)
                    if len(raw) < 16:
                        return None
                    timescale = int.from_bytes(raw[8:12], "big")
                    duration = int.from_bytes(raw[12:16], "big")
                else:
                    return None
                if timescale <= 0:
                    return None
                return round(duration / timescale, 2)
    return None


def mp4_duration_seconds(path):
    """Length of an MP4 in seconds, or None if it cannot be read. No ffprobe, no
    dependency. Cached per process by (path, mtime, size), so a rebuilt file is
    re-read and an unchanged one costs a stat."""
    try:
        st = os.stat(path)
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if key in _MP4_DURATION_CACHE:
        return _MP4_DURATION_CACHE[key]
    try:
        value = _mp4_duration_uncached(path)
    except (OSError, ValueError):
        value = None
    if len(_MP4_DURATION_CACHE) >= _MP4_CACHE_MAX:
        _MP4_DURATION_CACHE.clear()
    _MP4_DURATION_CACHE[key] = value
    return value


# --- Video sidecars (RL-19) ---------------------------------------------------
# Files that live beside <name>.mp4 and share its life: a poster, a hover-scrub
# sprite, and (daily/event clips only) the per-frame clock times. Longest suffix
# first, so "<name>.sprite.jpg" is never read as a poster called "<name>.sprite".
SIDECAR_SUFFIXES = (".sprite.jpg", ".frames.json", ".jpg")
VIDEO_KIND_DIRS = ("daily", "yearly", "events")


def sidecar_suffix(name):
    """The sidecar suffix a file name ends with, or None."""
    for suffix in SIDECAR_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return suffix
    return None


def sidecar_path(video_path, suffix):
    video_path = Path(video_path)
    return video_path.with_name(video_path.name[:-len(".mp4")] + suffix)


def sidecar_paths(video_path):
    return [sidecar_path(video_path, s) for s in SIDECAR_SUFFIXES]


def remove_video_files(video_path):
    """Delete a video and its sidecars. The mp4 goes first and its failure
    propagates; a sidecar that cannot be removed is logged (the orphan sweep
    retries it) and never blocks the delete. Returns the sidecars removed."""
    video_path = Path(video_path)
    video_path.unlink()
    removed = []
    for side in sidecar_paths(video_path):
        try:
            side.unlink()
            removed.append(side)
        except FileNotFoundError:
            pass
        except OSError:
            logging.getLogger("timelapse").warning(
                "could not remove sidecar %s (the orphan sweep will retry)", side.name)
    return removed


def sweep_orphan_sidecars(cfg):
    """Remove sidecars whose mp4 is gone (a delete done by hand, a crash between
    the two unlinks). Returns the number removed."""
    root = videos_dir(cfg)
    removed = 0
    if not root.is_dir():
        return 0
    for kind in VIDEO_KIND_DIRS:
        for kind_dir in root.glob(f"*/{kind}"):
            if not kind_dir.is_dir() or kind_dir.is_symlink():
                continue
            for f in kind_dir.iterdir():
                suffix = sidecar_suffix(f.name)
                if suffix is None or not f.is_file() or f.is_symlink():
                    continue
                if (kind_dir / (f.name[:-len(suffix)] + ".mp4")).exists():
                    continue
                try:
                    f.unlink()
                    removed += 1
                except OSError:
                    logging.getLogger("timelapse").warning(
                        "could not remove orphaned sidecar %s", f.name)
    return removed


def snapshots_dir(cfg) -> Path:
    return cfg["storage"]["root"] / "snapshots"


def videos_dir(cfg) -> Path:
    return cfg["storage"]["root"] / "videos"


def yearly_frames_dir(cfg) -> Path:
    return cfg["storage"]["root"] / "yearly_frames"


_DAY_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NEWEST_FRAME_CACHE = {}       # (camera dir, ((day, mtime_ns), ...)) -> Path | None


def newest_frame(cfg, camera):
    """Path of a camera's newest captured frame, or None if it has none.

    "Newest" is by file mtime, never by name. A night-mode camera buckets
    noon-to-noon, so one day folder holds both 23:59 and 02:00 frames and the
    later frame (02:00) sorts BEFORE the earlier one by filename. Only the two
    newest day folders are scanned (the latest frame can only be in one of
    them, and the second covers a fresh folder that is still empty). Only
    *.jpg directly inside a day folder counts: that excludes the offposition/
    quarantine subfolder and in-flight *.jpg.part temp files, exactly as the
    video builds do.
    """
    cam_dir = snapshots_dir(cfg) / camera
    try:
        days = sorted((d for d in cam_dir.iterdir()
                       if d.is_dir() and _DAY_DIR_RE.match(d.name)),
                      key=lambda d: d.name, reverse=True)[:2]
        # A frame lands by rename and pruning deletes, and both change the day
        # folder's mtime, so while neither folder has changed the last answer
        # still holds. Today's folder can hold thousands of frames, and the
        # Home page asks for every camera's newest frame several times per load.
        key = (str(cam_dir), tuple((d.name, d.stat().st_mtime_ns) for d in days))
    except OSError:
        return None
    if key in _NEWEST_FRAME_CACHE:
        return _NEWEST_FRAME_CACHE[key]
    best, best_mtime = None, None
    for day in days:
        try:
            entries = list(os.scandir(day))
        except OSError:
            continue
        for entry in entries:
            if not entry.name.endswith(".jpg"):
                continue
            try:
                if not entry.is_file():
                    continue
                mtime = entry.stat().st_mtime
            except OSError:        # pruned or replaced between listing and stat
                continue
            if best_mtime is None or mtime > best_mtime:
                best, best_mtime = Path(entry.path), mtime
    if len(_NEWEST_FRAME_CACHE) > 256:
        _NEWEST_FRAME_CACHE.clear()
    _NEWEST_FRAME_CACHE[key] = best
    return best


def last_conditions_entry(root):
    """The newest valid line of the newest conditions log under `root`, or None.

    capture only appends when the tag set (or a tag's camera scope) changes, so
    the current state is the last valid line of the newest file. Unparseable
    lines (an interrupted append) are skipped."""
    d = Path(root) / "conditions"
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
            if isinstance(entry, dict) and isinstance(entry.get("tags"), list):
                return entry
    return None
