"""Shared config loading and storage-path helpers for the timelapse scripts.

Secrets never live in config.yaml. Any ${VAR} in the config is substituted
from the environment at load time, and a .env file next to this module is
loaded first (without overriding real environment variables, so Docker /
systemd values win). See config.example.yaml and .env.example.
"""

import contextlib
import errno
import getpass
import json
import logging
import math
import os
import re
import shutil
import stat
import subprocess
import time
import uuid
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
# RL-54: the config lives in its own directory, so a replaced config.yaml can't
# detach a single-file bind mount (systemd ReadWritePaths, Docker volume).
CONFIG_DIR = APP_ROOT / "config"
DEFAULT_CONFIG = CONFIG_DIR / "config.yaml"
LEGACY_CONFIG = APP_ROOT / "config.yaml"


def default_config_path():
    """(path, warnings) for when no --config / REOLAPSE_CONFIG was given.

    The new config/config.yaml wins; the legacy APP_ROOT/config.yaml is used
    only when the new one is absent (an unmigrated install, or Docker with an
    old compose file). With neither, the new path is returned so a "not found"
    error names where to put it. Both present: the new one, plus a warning."""
    new, legacy = Path(DEFAULT_CONFIG), Path(LEGACY_CONFIG)
    if new.exists():
        if legacy.exists():
            return new, [f"Both {new} and {legacy} exist. {new} is the one in use; "
                         f"{legacy} is ignored. Delete it, or merge anything you "
                         "still need into the new one."]
        return new, []
    if legacy.exists():
        return legacy, []
    return new, []


def config_path_or_default(explicit=None, log=None):
    """The path to use: `explicit` as given (no lookup, no warnings), else the
    default lookup, logging its warnings at WARNING when `log` is given."""
    if explicit:
        return Path(explicit)
    path, warnings = default_config_path()
    for w in warnings:
        # Once per process per message: load_config(None) runs in loops (the
        # scheduler polls it) and must not repeat the same line forever.
        if log is not None or w not in _WARNED:
            _WARNED.add(w)
            (log or logging.getLogger("common")).warning("%s", w)
    return path


_WARNED = set()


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


def config_write_problem(path):
    """None when this process can write `path` (and its .bak, if there is one);
    otherwise a short plain-text reason for the Config page (RL-54)."""
    path = Path(path)
    bak = path.with_name(path.name + ".bak")
    targets = [path] + ([bak] if bak.exists() else [])
    readonly = False
    try:
        readonly = bool(os.statvfs(path).f_flag & os.ST_RDONLY)
    except (OSError, AttributeError):
        pass
    if readonly:
        return _READONLY_TEXT
    for t in targets:
        if not os.access(t, os.W_OK):
            return _permission_text(t)
    return None


_READONLY_TEXT = ("The config file is on a read-only mount, so it can't be saved from here. "
                  "In Docker this is by design: edit config/config.yaml on the host and the "
                  "app picks it up. On a systemd install, run upgrade.sh, which moves the "
                  "config to its own directory.")


def _permission_text(path):
    owner = "<you>"
    try:
        import pwd
        owner = pwd.getpwuid(os.stat(path).st_uid).pw_name
    except (ImportError, KeyError, OSError):
        pass
    return (f"The web service can't write {path} (its owner or mode changed, usually "
            "after an editor or `sed -i` rewrote it). Fix with "
            f"`sudo chown {owner}:reolapse {path} && sudo chmod 660 {path}` "
            "or re-run upgrade.sh.")


def config_write_error_text(exc, path=None):
    """The specific reason for a failed config write, built from the errno
    only (never str(exc), which can carry paths), or None for any other error."""
    code = getattr(exc, "errno", None)
    if code == errno.EROFS:
        return _READONLY_TEXT
    if code in (errno.EACCES, errno.EPERM):
        return _permission_text(path) if path else _permission_text("config/config.yaml")
    return None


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
    # RL-56: free space at or below this many MB counts as "full" (cameras read
    # "Can't save", not "Offline"); and the heavy-day check: warn when the free
    # space is below this % of the heaviest recent day's growth (0 = off).
    "attention_disk_full_mb": (500, 50, 50000),  # live
    "attention_heavy_day_pct": (100, 0, 500),    # live: 0 turns the heavy-day warning off
    "whats_new_days": (14, 0, 365),              # live: days the What's new banner shows after an upgrade; 0 = never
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

    config_path = config_path_or_default(config_path).resolve()
    if not config_path.exists():
        raise SystemExit(
            f"Config file not found: {config_path}\n"
            "Copy config.example.yaml to config/config.yaml and edit it first."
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
        # Against the install directory, whatever config_path is (RL-54).
        root = (APP_ROOT / root).resolve()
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


def event_max_frames(cfg, tag):
    """Longest a weather-event clip for `tag` may be, in frames, or None when
    no ceiling applies (RL-57). events_video.max_seconds_by_tag[tag] wins over
    events_video.max_seconds; 0 (the default), a missing or an invalid value
    means off. The cap never undercuts the floor (event_min_frames).
    """
    ev = cfg.get("events_video") or {}
    by_tag = ev.get("max_seconds_by_tag")

    value = by_tag.get(tag) if isinstance(by_tag, dict) else None
    if value is None:
        value = ev.get("max_seconds")
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None

    fps = ev.get("fps", 30)
    try:
        fps = float(fps)
    except (TypeError, ValueError):
        fps = 30.0
    fps = max(1.0, fps)
    return max(event_min_frames(cfg), math.floor(seconds * fps))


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


def classify_save_problem(exc) -> str:
    """Why a local write failed, from the errno only (never the message, which
    can carry a path): disk_full, read_only, permission, or write_failed.
    Separate from classify_capture_failure, whose values availability and the
    miss log already depend on."""
    code = getattr(exc, "errno", None)
    if code in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
        return "disk_full"
    if code == errno.EROFS:
        return "read_only"
    if code in (errno.EACCES, errno.EPERM):
        return "permission"
    return "write_failed"


CAPTURE_STATUS_NAME = "capture_status.json"
CAPTURE_STATUS_VERSION = 1
CAPTURE_STATUS_MAX_BYTES = 1024 * 1024   # an existing file larger than this is recreated
_status_log = logging.getLogger("capture_status")


def capture_status_path(cfg) -> Path:
    return cfg["storage"]["root"] / CAPTURE_STATUS_NAME


def capture_status_size(n_cameras) -> int:
    """Fixed size of the status file: 512 bytes per camera, rounded up to whole
    4 KiB blocks. Never changes while the camera list does not."""
    return 4096 * math.ceil(max(1, n_cameras) * 512 / 4096)


class CaptureStatus:
    """Why capture can't save a frame, kept where a full disk cannot stop it.

    capture_misses.jsonl is appended to, which needs new blocks, so on a full
    disk nothing durable says why frames stopped. This file is created once at
    a fixed size and every update overwrites it IN PLACE (open r+b, write the
    whole padded document at offset 0, fsync); rewriting blocks that are
    already allocated needs no free space on ext4/xfs. It is only written on a
    state change, never per frame, and it is best-effort: nothing here raises
    into the capture loop.
    """

    def __init__(self, cfg, camera_names):
        self.path = capture_status_path(cfg)
        self.state = {}
        self.names = []
        self.size = capture_status_size(0)
        self._warned = False
        self._dirty = False
        self.writes = 0            # file writes made, for tests and diagnostics
        self.reconfigure(camera_names)

    def reconfigure(self, camera_names):
        """(Re)create the file for this camera list (start, or a hot reload that
        changed the cameras). A camera that stays keeps its state; no write when
        the list is unchanged."""
        names = list(camera_names)
        if names == self.names and self.state:
            return
        self.names = names
        self.size = capture_status_size(len(names))
        # Never shrink a file that is already allocated: fewer cameras would
        # otherwise mean a truncating rewrite, which on a full disk leaves an
        # empty file that can never be written again. Kept within whole blocks
        # and a sane bound, so a stray file can't make it huge.
        try:
            have = os.path.getsize(self.path)
        except OSError:
            have = 0
        if self.size < have <= CAPTURE_STATUS_MAX_BYTES and have % 4096 == 0:
            self.size = have
        self.state = {n: self.state.get(n, {"state": "ok"}) for n in names}
        self._write(create=True)

    def ok(self, name):
        """A frame was saved for this camera."""
        try:
            cur = self.state.get(name)
            if cur is None:
                return
            if cur.get("state") != "ok":
                self.state[name] = {"state": "ok"}
                self._write()
            elif self._dirty:
                self._write()        # an earlier write failed; retry now it may work
        except Exception:
            _status_log.debug("capture status update failed", exc_info=True)

    def failed(self, name, reason, exc=None, detail=None, when=None):
        """The final attempt for this camera failed."""
        try:
            if name not in self.state:
                return
            problem = classify_save_problem(exc) if reason == "write_failed" else None
            cur = self.state[name]
            if cur.get("state") == "failing" and cur.get("reason") == reason \
                    and cur.get("problem") == problem:
                if self._dirty:
                    self._write()
                return
            since = cur.get("since") if cur.get("state") == "failing" else None
            entry = {"state": "failing", "reason": reason,
                     "since": since or (when or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")}
            if problem:
                entry["problem"] = problem
            if detail:
                entry["detail"] = str(detail)[:200]
            self.state[name] = entry
            self._write()
        except Exception:
            _status_log.debug("capture status update failed", exc_info=True)

    def _document(self, with_detail=True):
        cams = {}
        for name in self.names:
            entry = dict(self.state.get(name) or {"state": "ok"})
            if not with_detail:
                entry.pop("detail", None)
            cams[name] = entry
        return {"version": CAPTURE_STATUS_VERSION,
                "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "cameras": cams}

    def _payload(self):
        """The document as bytes padded with spaces to exactly self.size. Detail
        goes first when it does not fit, then whole camera entries (ok ones
        first): a reader treats a camera that is absent as having no error."""
        doc = self._document()
        raw = json.dumps(doc).encode("utf-8")
        if len(raw) > self.size:
            doc = self._document(with_detail=False)
            raw = json.dumps(doc).encode("utf-8")
        if len(raw) > self.size:
            order = [n for n in doc["cameras"] if doc["cameras"][n]["state"] == "ok"] \
                + [n for n in reversed(list(doc["cameras"])) if doc["cameras"][n]["state"] != "ok"]
            for victim in order:
                del doc["cameras"][victim]
                raw = json.dumps(doc).encode("utf-8")
                if len(raw) <= self.size:
                    break
        if len(raw) > self.size:
            raw = b"{}"
        return raw + b" " * (self.size - len(raw))

    def _write(self, create=False):
        try:
            data = self._payload()
            assert len(data) == self.size
            try:
                in_place = os.path.getsize(self.path) == self.size
            except OSError:
                in_place = False
            if in_place:
                # Already allocated at the right size: overwrite, no growth.
                with open(self.path, "r+b") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
            self.writes += 1
            self._dirty = False
        except Exception as exc:
            self._dirty = True
            if not self._warned:
                self._warned = True
                _status_log.warning("could not write %s (%s); the Home page will not be able "
                                    "to say why frames stop saving", self.path.name,
                                    classify_save_problem(exc))


def read_capture_status(cfg) -> dict:
    """{camera: {"reason", "problem", "since"}} for cameras whose last save
    failed, from the status file. Missing, corrupt or another version -> {}.
    The detail is never returned (it can quote an exception)."""
    try:
        doc = json.loads(capture_status_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict) or doc.get("version") != CAPTURE_STATUS_VERSION \
            or not isinstance(doc.get("cameras"), dict):
        return {}
    out = {}
    for name, entry in doc["cameras"].items():
        if isinstance(entry, dict) and entry.get("state") == "failing":
            out[name] = {k: entry.get(k) for k in ("reason", "problem", "since")}
    return out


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


# --- JPEG size (RL-46) ---------------------------------------------------------
# Only the header is read: the size sits in the first SOF segment, normally in
# the first couple of KB. The cap stops a corrupt file from making a size check
# read a whole image (or, for a path, a whole multi-MB frame per call).
JPEG_SIZE_READ_CAP = 64 * 1024
_JPEG_SIZE_FIRST_READ = 4096
_JPEG_SOF_MARKERS = (0xC0, 0xC1, 0xC2)      # baseline, extended sequential, progressive
_JPEG_NO_LENGTH = frozenset([0x01, 0xD8, 0xD9, *range(0xD0, 0xD8)])


def _jpeg_sof(buf):
    """(w, h) from the first SOF in `buf`; "more" when `buf` ran out before one
    was found (the caller may have more bytes); None when it cannot be a JPEG
    or there is no SOF before the scan data starts."""
    if buf[:2] != b"\xff\xd8":
        return None
    i, n = 2, len(buf)
    while True:
        # Find the next marker: 0xFF followed by a non-0xFF, non-zero byte.
        while i < n and buf[i] != 0xFF:
            i += 1
        while i < n and buf[i] == 0xFF:
            i += 1
        if i >= n:
            return "more"
        marker = buf[i]
        i += 1
        if marker == 0x00:
            continue                    # a stuffed 0xFF inside data, not a marker
        if marker in _JPEG_NO_LENGTH:
            if marker == 0xD9:
                return None             # EOI before any frame header
            continue
        if marker == 0xDA:
            return None                 # scan data begins; no frame header seen
        if i + 2 > n:
            return "more"
        length = int.from_bytes(buf[i:i + 2], "big")
        if length < 2:
            return None
        if marker in _JPEG_SOF_MARKERS:
            if length < 8:
                return None
            if i + 7 > n:
                return "more"
            height = int.from_bytes(buf[i + 3:i + 5], "big")
            width = int.from_bytes(buf[i + 5:i + 7], "big")
            return (width, height) if width and height else None
        i += length


def jpeg_size(source):
    """(width, height) of a JPEG given as bytes or a path, or None for anything
    that is not a JPEG with a readable frame header (missing, empty, truncated,
    not an image). Reads at most JPEG_SIZE_READ_CAP bytes. Never raises."""
    try:
        if isinstance(source, (bytes, bytearray, memoryview)):
            head = bytes(source[:JPEG_SIZE_READ_CAP])
            found = _jpeg_sof(head)
        else:
            with open(source, "rb") as f:
                head = f.read(_JPEG_SIZE_FIRST_READ)
                found = _jpeg_sof(head)
                if found == "more" and len(head) == _JPEG_SIZE_FIRST_READ:
                    head += f.read(JPEG_SIZE_READ_CAP - len(head))
                    found = _jpeg_sof(head)
    except (OSError, ValueError, TypeError):
        return None
    return None if found == "more" else found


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


# daily_video.max_mismatched_frames (RL-46): how many frames of a day may differ
# in size from the day's usual one before the build resizes them instead of
# skipping them. (default, min, max), a frame count; 0 = always resize.
DAILY_MAX_MISMATCHED = (360, 0, 100000)


def daily_max_mismatched_valid(value):
    _default, lo, hi = DAILY_MAX_MISMATCHED
    return isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi


def daily_max_mismatched_frames(cfg, warn=None):
    """daily_video.max_mismatched_frames, or its default when absent or invalid."""
    return _daily_video_int(cfg, "max_mismatched_frames", DAILY_MAX_MISMATCHED, warn)


# yearly.mismatched_resolution (RL-46): what the yearly build does with archived
# frames whose size differs from the year's usual one.
YEARLY_MISMATCH_MODES = ("resize", "drop")
DEFAULT_YEARLY_MISMATCH = "resize"


def yearly_mismatched_resolution(cfg, warn=None):
    """yearly.mismatched_resolution, or "resize" when absent or unknown."""
    yearly = (cfg or {}).get("yearly")
    value = yearly.get("mismatched_resolution") if isinstance(yearly, dict) else None
    if value is None:
        return DEFAULT_YEARLY_MISMATCH
    if isinstance(value, str) and value in YEARLY_MISMATCH_MODES:
        return value
    if warn:
        warn(f"yearly.mismatched_resolution={value!r} is not one of "
             f"{', '.join(YEARLY_MISMATCH_MODES)}; using {DEFAULT_YEARLY_MISMATCH}")
    return DEFAULT_YEARLY_MISMATCH


def capture_resolution_check(cfg, warn=None):
    """capture.resolution_check (RL-46): compare each snapshot's size with the
    camera's configured main-stream size. On unless explicitly false."""
    capture = (cfg or {}).get("capture")
    value = capture.get("resolution_check") if isinstance(capture, dict) else None
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if warn:
        warn(f"capture.resolution_check={value!r} is not true or false; using true")
    return True


# daily_video.encoder / vaapi_device (RL-45). `auto` uses the GPU when the probe
# passes and falls back to libx264; `software` never touches it.
VIDEO_ENCODERS = ("auto", "software")
DEFAULT_VIDEO_ENCODER = "auto"
DEFAULT_VAAPI_DEVICE = "/dev/dri/renderD128"
# One DRM node name under /dev/dri/ and nothing else: the value reaches an
# ffmpeg argv, so no "..", no extra slashes.
VAAPI_DEVICE_RE = re.compile(r"^/dev/dri/[A-Za-z0-9_-]+$")


def vaapi_device_valid(value):
    return isinstance(value, str) and bool(VAAPI_DEVICE_RE.match(value))


def video_encoder(cfg, warn=None):
    """daily_video.encoder, or "auto" when absent or unknown."""
    dv = (cfg or {}).get("daily_video")
    value = dv.get("encoder") if isinstance(dv, dict) else None
    if value is None:
        return DEFAULT_VIDEO_ENCODER
    if isinstance(value, str) and value in VIDEO_ENCODERS:
        return value
    if warn:
        warn(f"daily_video.encoder={value!r} is not one of "
             f"{', '.join(VIDEO_ENCODERS)}; using {DEFAULT_VIDEO_ENCODER}")
    return DEFAULT_VIDEO_ENCODER


def vaapi_device(cfg, warn=None):
    """daily_video.vaapi_device, or the default node when absent or invalid."""
    dv = (cfg or {}).get("daily_video")
    value = dv.get("vaapi_device") if isinstance(dv, dict) else None
    if value is None:
        return DEFAULT_VAAPI_DEVICE
    if vaapi_device_valid(value):
        return value
    if warn:
        warn(f"daily_video.vaapi_device={value!r} is not a /dev/dri/ device node; "
             f"using {DEFAULT_VAAPI_DEVICE}")
    return DEFAULT_VAAPI_DEVICE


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


# --- Build queue (RL-45) -------------------------------------------------------
# The web app and capture never run a video encode themselves: they drop a small
# JSON request here, and a build runner (reolapse-build.service natively, the
# scheduler in Docker) executes it. Only the runner holds the GPU, so the GPU
# driver's kernel surface is never behind the LAN-facing web process.
#
# Every request file is untrusted input to the runner (a writer with access to
# the storage directory could put anything in it), so it is parsed through
# clean_build_request() and the runner builds its argv from the cleaned values.
BUILD_REQUESTS_DIR = "build_requests"
BUILD_REQUEST_MAX_BYTES = 4096
BUILD_REQUEST_MAX_PENDING = 200
BUILD_REQUEST_KINDS = ("daily", "yearly", "thumbs")
BUILD_REQUEST_SOURCES = ("web", "capture", "mqtt")
BUILD_REQUEST_NAME_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{32}\.json$")
_REQUEST_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A writer's temp file (".<name>.tmp") is left alone while it is this young.
BUILD_REQUEST_TMP_GRACE_SECONDS = 60


class BuildQueueFull(Exception):
    pass


def build_requests_dir(cfg) -> Path:
    return cfg["storage"]["root"] / BUILD_REQUESTS_DIR


def clean_build_request(cfg, data):
    """(request, None) for a usable request, else (None, short reason). Only the
    known keys survive and every value is re-validated: kind from a whitelist,
    date/year by pattern and parse, camera by membership in the CURRENT config,
    so nothing from a file can reach an argv unchecked."""
    if not isinstance(data, dict):
        return None, "not a JSON object"
    kind = data.get("kind")
    if kind not in BUILD_REQUEST_KINDS:
        return None, "unknown kind"
    camera = data.get("camera")
    if camera is not None:
        names = [c.get("name") for c in (cfg.get("cameras") or []) if isinstance(c, dict)]
        if not isinstance(camera, str) or camera not in names:
            return None, "camera is not in the config"
    date = year = None
    redo = False
    if kind == "daily":
        raw = data.get("date")
        if not isinstance(raw, str) or not _REQUEST_DATE_RE.match(raw):
            return None, "bad date"
        try:
            date = datetime.strptime(raw, "%Y-%m-%d").date().isoformat()
        except ValueError:
            return None, "bad date"
    elif kind == "yearly":
        raw = data.get("year")
        if isinstance(raw, bool) or not isinstance(raw, int) or not 2000 <= raw <= 2100:
            return None, "bad year"
        year = raw
    else:
        if data.get("redo") is not True:
            return None, "thumbs requests need redo: true"
        redo = True
    source = data.get("source")
    requested_at = data.get("requested_at")
    if not (isinstance(requested_at, str) and len(requested_at) <= 40):
        requested_at = None
    else:
        try:
            datetime.fromisoformat(requested_at)
        except ValueError:
            requested_at = None
    return {"kind": kind, "date": date, "year": year, "camera": camera, "redo": redo,
            "source": source if source in BUILD_REQUEST_SOURCES else None,
            "requested_at": requested_at}, None


def build_request_key(request):
    """What makes two requests the same build."""
    return (request["kind"], request["date"], request["year"], request["camera"], request["redo"])


def build_request_label(request):
    return {"daily": request["date"], "yearly": str(request["year"]),
            "thumbs": "previews"}[request["kind"]]


def read_build_request(cfg, path):
    """(request, None) or (None, reason) for one request file. The file is
    opened without following a symlink and at most BUILD_REQUEST_MAX_BYTES + 1
    bytes are read, so a huge or hostile file costs nothing."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return None, "not a regular file"
        if st.st_size > BUILD_REQUEST_MAX_BYTES:
            return None, "too large"
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            raw = os.read(fd, BUILD_REQUEST_MAX_BYTES + 1)
        finally:
            os.close(fd)
        if len(raw) > BUILD_REQUEST_MAX_BYTES:
            return None, "too large"
        data = json.loads(raw.decode("utf-8"))
    except OSError:
        return None, "unreadable"
    except (ValueError, UnicodeDecodeError):
        return None, "not valid JSON"
    return clean_build_request(cfg, data)


def _request_entries(cfg):
    root = build_requests_dir(cfg)
    try:
        return sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return []


def pending_build_requests(cfg):
    """Paths of the queued request files, oldest first (the name starts with a
    UTC timestamp). Only well-named regular files; see stray_build_request_entries."""
    out = []
    for entry in _request_entries(cfg):
        try:
            if BUILD_REQUEST_NAME_RE.match(entry.name) and entry.is_file(follow_symlinks=False):
                out.append(Path(entry.path))
        except OSError:
            continue
    return out


def stray_build_request_entries(cfg, now=None):
    """Everything in the queue directory that is NOT a well-named request file
    and not a writer's fresh temp file: the runner deletes these, or the path
    unit that watches the directory would fire forever."""
    now = now if now is not None else time.time()
    out = []
    for entry in _request_entries(cfg):
        try:
            if BUILD_REQUEST_NAME_RE.match(entry.name) and entry.is_file(follow_symlinks=False):
                continue
            if entry.name.startswith(".") and entry.name.endswith(".tmp"):
                if now - entry.stat(follow_symlinks=False).st_mtime < BUILD_REQUEST_TMP_GRACE_SECONDS:
                    continue
            out.append(Path(entry.path))
        except OSError:
            continue
    return out


def build_request_summaries(cfg, limit=20):
    """Cleaned view of what is queued, for the web UI: no file names, no
    paths. Unusable files are left out (the runner deals with them)."""
    out = []
    for path in pending_build_requests(cfg):
        request, _problem = read_build_request(cfg, path)
        if request:
            out.append({"kind": request["kind"], "label": build_request_label(request),
                        "camera": request["camera"], "requested_at": request["requested_at"]})
        if len(out) >= limit:
            break
    return out


def queue_build(cfg, now=None, **request):
    """Queue one build. Returns (request, created): `created` is False when an
    identical request was already pending (the existing one is returned).
    Written through a temp file and os.replace so the runner never reads half of
    it. Raises ValueError for a request clean_build_request refuses and
    BuildQueueFull past BUILD_REQUEST_MAX_PENDING."""
    now = now or datetime.now(timezone.utc)
    stamp = now.replace(microsecond=0)
    body = dict(request)
    body.setdefault("redo", False)
    body["requested_at"] = stamp.isoformat()
    clean, problem = clean_build_request(cfg, body)
    if clean is None:
        raise ValueError(f"invalid build request: {problem}")
    pending = pending_build_requests(cfg)
    for path in pending:
        existing, _problem = read_build_request(cfg, path)
        if existing and build_request_key(existing) == build_request_key(clean):
            return existing, False
    if len(pending) >= BUILD_REQUEST_MAX_PENDING:
        raise BuildQueueFull(f"{len(pending)} builds are already queued")
    root = build_requests_dir(cfg)
    root.mkdir(parents=True, exist_ok=True, mode=0o750)
    name = f"{stamp.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex}.json"
    tmp = root / f".{name}.tmp"
    try:
        tmp.write_text(json.dumps(clean), encoding="utf-8")
        os.replace(tmp, root / name)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return clean, True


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
    "invalid_request": "A queued build request was not valid and was discarded",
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


# Encoders a history line may name (RL-45); "mixed" = both were used for one camera.
BUILD_HISTORY_ENCODERS = ("h264_vaapi", "libx264", "mixed")


def record_build_history(cfg, kind, label, cameras, ok, seconds, reason_key=None, now=None, retry=False,
                         encoders=None):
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
    if encoders:     # {camera: encoder} (RL-45); only known names are stored
        entry["encoders"] = {str(c): e for c, e in encoders.items() if e in BUILD_HISTORY_ENCODERS}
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
