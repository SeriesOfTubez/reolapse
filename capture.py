#!/usr/bin/env python3
"""Grab snapshots from Reolink cameras (or an NVR) for timelapse building.

Single shot (run from a scheduler):
    python capture.py

Continuous, aligned to the configured interval (run as a service / at startup):
    python capture.py --loop
"""

import argparse
import datetime as dt
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid

import requests
import urllib3

import events
import update_check
from common import (APP_ROOT, APP_VERSION, camera_daylight_config,
                    camera_events_enabled, camera_interval_seconds,
                    check_storage_writable, classify_capture_failure,
                    load_config, local_now,
                    local_today, probe_frame_count, record_capture_miss,
                    snapshots_dir, tzinfo_for, videos_dir)

# A "night" spans midnight, so night frames are bucketed by a noon-to-noon
# logical day (shift the timestamp back 12h). That makes one evening + the
# following morning land in a single folder — one continuous video — and sort
# in chronological order by filename.
NIGHT_DAY_SHIFT = dt.timedelta(hours=12)
# After a night's capture window closes in the morning, wait this long before
# kicking off its build, so the last frames are settled.
NIGHT_BUILD_DELAY = dt.timedelta(minutes=5)

log = logging.getLogger("capture")

JPEG_MAGIC = b"\xff\xd8"

# Floor on how often we poll a device for a snapshot. Sub-10s polling risks
# loading the camera/NVR (and hammers battery cameras behind a hub); 10s is
# also the storm-burst interval, so it's a sane, tested minimum. Enforced here
# and rejected by the web config validator.
MIN_INTERVAL_SECONDS = 10


class Conditions:
    """Tracks active weather/astronomy tags, throttled to poll_minutes.

    Tag changes are appended to data/conditions/<date>.jsonl — the metadata
    log that event videos and future search/filter features are built from.
    """

    def __init__(self, cfg):
        wcfg = cfg.get("events") or {}
        self.wcfg = wcfg
        self.cfg = cfg
        self.enabled = (bool(wcfg.get("weather_enabled")) or bool(wcfg.get("lunar_enabled"))
                        or bool(wcfg.get("season_enabled")))
        self.log_dir = cfg["storage"]["root"] / "conditions"
        self.ephem_dir = cfg["storage"]["root"] / "ephemeris"
        self.tags = {}
        self._known = None
        self._last_poll = None
        # Last successful result per source, so a failed poll can carry the
        # previous answer forward instead of reading as all-clear.
        self._last_good = {}

    def _stale_grace(self):
        """How long a failed source keeps reporting its last known tags.

        Defaults to three polls: long enough to ride out the API timeouts and
        502/503s these free services hand out regularly, short enough that a
        genuinely ended storm clears promptly.
        """
        configured = self.wcfg.get("stale_grace_minutes")
        if configured is not None:
            try:
                return max(0.0, float(configured)) * 60
            except (TypeError, ValueError):
                pass
        return self.wcfg.get("poll_minutes", 5) * 60 * 3

    def refresh(self):
        if not self.enabled:
            return
        now = dt.datetime.now()
        poll_secs = self.wcfg.get("poll_minutes", 5) * 60
        if self._last_poll and (now - self._last_poll).total_seconds() < poll_secs:
            return
        self._last_poll = now

        results = events.poll_sources(self.wcfg, self.ephem_dir)
        grace = self._stale_grace()
        tags = {}
        for name, result in results.items():
            if result["ok"]:
                self._last_good[name] = (now, result["tags"])
                source_tags = result["tags"]
            else:
                # A source we couldn't reach tells us nothing — hold its last
                # answer briefly rather than letting a blip cancel a burst.
                when, previous = self._last_good.get(name, (None, {}))
                if when is None or (now - when).total_seconds() > grace or not previous:
                    continue
                source_tags = previous
                log.info("%s unreachable; holding %s for up to %.0f more min",
                         name, sorted(previous) or "no tags",
                         (grace - (now - when).total_seconds()) / 60)
            for tag, reason in source_tags.items():
                tags.setdefault(tag, reason)

        for tag in self.wcfg.get("force_tags") or []:  # testing hook
            tags.setdefault(tag, "forced via config")
        self.tags = tags

        if set(self.tags) != self._known:
            log.info("conditions now: %s", sorted(self.tags) or "clear")
            self.log_dir.mkdir(parents=True, exist_ok=True)
            entry = {"ts": now.strftime("%Y-%m-%d %H:%M:%S"),
                     "tags": sorted(self.tags), "detail": self.tags}
            with open(self.log_dir / f"{now:%Y-%m-%d}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
            # Only now is the change actually recorded. Marking it known
            # before the write meant a failed write (a full disk) lost the
            # change for good: the next poll saw no difference and never
            # retried, so a storm could begin and end with nothing in the
            # log to rebuild its event clip from.
            self._known = set(self.tags)

    def interval(self, base_seconds, events_enabled=True):
        """The effective interval for one camera: shortened to the burst
        interval while a burst tag is active, otherwise its base interval.

        A camera with events_enabled: false never bursts — it holds its base
        interval through the storm, since the weather isn't visible from it.
        """
        if not events_enabled:
            return base_seconds
        burst_tags = set(events.effective_tags(self.cfg, "burst_tags"))
        if burst_tags & set(self.tags):
            return max(MIN_INTERVAL_SECONDS, self.wcfg.get("burst_interval_seconds", 10))
        return base_seconds


class DaylightWindow:
    """Computes today's sunrise/sunset capture window (with a buffer) once
    per day and caches it — capture ticks call this far more often than the
    sun rises.

    One instance per camera: settings come from camera_daylight_config, so a
    camera can run night mode while the rest of the setup stays on daylight.

    Uses the same location config as weather/lunar tagging (events.zip or
    latitude/longitude), independent of whether either of those is enabled.
    Fails open (captures all day) if location or the sunrise/sunset lookup
    is unavailable, same policy as the rest of capture.py's checks.
    """

    def __init__(self, cfg, tz=None, cam=None):
        self.cfg = camera_daylight_config(cfg, cam or {})
        self.label = (cam or {}).get("name", "global")
        self.enabled = bool(self.cfg.get("enabled"))
        # "day" captures inside the sunrise/sunset window; "night" captures its
        # complement (the dark hours), which spans midnight.
        self.mode = (self.cfg.get("mode") or "day").strip().lower()
        self.events_cfg = cfg.get("events") or {}
        self.ephem_dir = cfg["storage"]["root"] / "ephemeris"
        self.tz = tz
        self._cached_date = None
        self._window = (None, None)

    @property
    def night(self) -> bool:
        return self.enabled and self.mode == "night"

    def window_for(self, today):
        if today != self._cached_date:
            self._cached_date = today
            self._window = self._compute(today)
        return self._window

    def _compute(self, today):
        buffer_min = self.cfg.get("buffer_minutes", 0)
        try:
            lat, lon = events.resolve_location(self.events_cfg)
            sunrise, sunset = events.sunrise_sunset(today, lat, lon, self.ephem_dir, self.tz)
        except Exception as exc:
            log.warning("%s: daylight window unavailable, capturing all day: %s",
                        self.label, exc)
            return None, None
        if sunrise:
            sunrise = (dt.datetime.combine(today, sunrise)
                       - dt.timedelta(minutes=buffer_min)).time()
        if sunset:
            sunset = (dt.datetime.combine(today, sunset)
                      + dt.timedelta(minutes=buffer_min)).time()
        log.info("%s: daylight window for %s: %s - %s", self.label, today,
                 sunrise.strftime("%H:%M") if sunrise else "n/a",
                 sunset.strftime("%H:%M") if sunset else "n/a")
        return sunrise, sunset


def jpeg_with_comment(data: bytes, payload: dict) -> bytes:
    """Insert a JPEG COM segment (readable by exiftool as 'Comment') after SOI."""
    com = json.dumps(payload, separators=(",", ":")).encode()
    segment = b"\xff\xfe" + (len(com) + 2).to_bytes(2, "big") + com
    return data[:2] + segment + data[2:]


def api_url(cam, host=None) -> str:
    scheme = "https" if cam.get("https") else "http"
    return f"{scheme}://{host or cam['host']}/cgi-bin/api.cgi"


def ptz_at_home(cam, capture_cfg):
    """For cameras with a ptz_home config: is the camera at its home position?

    Returns True when at home (or when the check can't run — fail open so a
    flaky position API never silences capture). The position query goes to the
    camera itself when ptz_home.host is set, because NVRs proxy only the pan
    axis of GetPtzCurPos.
    """
    home = cam.get("ptz_home")
    if not home:
        return True
    try:
        resp = requests.post(
            api_url(cam, host=home.get("host")),
            params={"cmd": "GetPtzCurPos",
                    "user": cam["username"], "password": cam["password"]},
            json=[{"cmd": "GetPtzCurPos", "action": 0,
                   "param": {"PtzCurPos": {"channel": home.get("channel", 0)}}}],
            timeout=capture_cfg.get("timeout_seconds", 15),
            verify=cam.get("verify_ssl", True),
        )
        pos = resp.json()[0]["value"]["PtzCurPos"]
    except Exception as exc:
        log.warning("%s: PTZ position check failed (%s); keeping frame", cam["name"], exc)
        return True
    tol = home.get("tolerance", 10)
    pan, tilt = pos.get("Ppos"), pos.get("Tpos")
    if pan is not None and abs(pan - home["pan"]) > tol:
        return False
    if tilt is not None and "tilt" in home and abs(tilt - home["tilt"]) > tol:
        return False
    return True


def take_snapshot(cam, capture_cfg, out_root, now, quarantine=False, tags=None):
    params = {
        "cmd": "Snap",
        "channel": cam.get("channel", 0),
        "rs": uuid.uuid4().hex[:16],
        "user": cam["username"],
        "password": cam["password"],
    }
    resp = requests.get(
        api_url(cam),
        params=params,
        timeout=capture_cfg.get("timeout_seconds", 15),
        verify=cam.get("verify_ssl", True),
    )
    resp.raise_for_status()
    data = resp.content
    if not data.startswith(JPEG_MAGIC):
        # Reolink returns a JSON error body with HTTP 200 on bad auth etc.
        raise RuntimeError(f"response is not a JPEG: {data[:200]!r}")
    if tags:
        data = jpeg_with_comment(data, {"tags": tags})

    day_dir = out_root / cam["name"] / now.strftime("%Y-%m-%d")
    if quarantine:
        # Off-position frames are kept but excluded from video builds
        # (which only read *.jpg directly inside the day folder).
        day_dir = day_dir / "offposition"
    day_dir.mkdir(parents=True, exist_ok=True)
    path = day_dir / (now.strftime("%H%M%S") + ".jpg")
    # Write to a temp file beside the target and rename into place. A partial
    # or failed write (a full disk, most obviously) then leaves nothing behind
    # instead of a zero-byte .jpg, which ffmpeg's image2 demuxer cannot decode
    # -- one such frame silently truncates a day's video, or kills the build
    # outright if it happens to sort first. The .part suffix keeps the temp out
    # of the *.jpg glob the builds read.
    tmp = path.with_name(path.name + ".part")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return path, len(data)


def parse_hhmm(value):
    if not value:
        return None
    hour, minute = value.split(":")
    return dt.time(int(hour), int(minute))


def within_window(now, capture_cfg, daylight=None) -> bool:
    if daylight and daylight.enabled:
        start, end = daylight.window_for(now.date())
        if start is None and end is None:
            return True  # sunrise/sunset unavailable -> fail open (capture)
        in_daylight = not ((start and now.time() < start) or (end and now.time() > end))
        # Night mode captures the complement of the daylight window.
        return (not in_daylight) if daylight.mode == "night" else in_daylight

    start = parse_hhmm(capture_cfg.get("start_time"))
    end = parse_hhmm(capture_cfg.get("end_time"))
    if start and now.time() < start:
        return False
    if end and now.time() > end:
        return False
    return True


def prune_old_snapshots(cfg, tz=None):
    """Delete day folders past retention, but only once their daily video exists."""
    keep_days = cfg["storage"].get("keep_snapshots_days", 0)
    if not keep_days:
        return
    cutoff = local_today(tz) - dt.timedelta(days=keep_days)

    snap_root = snapshots_dir(cfg)
    if not snap_root.exists():
        return
    for cam_dir in snap_root.iterdir():
        if not cam_dir.is_dir():
            continue
        for day_dir in cam_dir.iterdir():
            try:
                day = dt.date.fromisoformat(day_dir.name)
            except ValueError:
                continue
            if day >= cutoff:
                continue
            video = videos_dir(cfg) / cam_dir.name / "daily" / f"{day_dir.name}.mp4"
            if not video.exists():
                log.warning(
                    "not pruning %s/%s: daily video was never built", cam_dir.name, day_dir.name
                )
                continue

            # A file existing is not proof its encode finished. A video cut
            # short by an unreadable input frame, or left behind by a build
            # that died, is worthless -- and the frames below it are its only
            # source, so deleting them is irreversible.
            #
            # Deliberately a floor rather than a like-for-like count: with
            # include_events off, a burst-heavy day legitimately leaves a large
            # share of its frames out of the daily video, so demanding a
            # matching count would refuse to prune perfectly good days and let
            # the disk fill. Exact completeness is enforced where it can be
            # known -- build_video verifies its own output before publishing.
            encoded = probe_frame_count(video)
            if encoded is None:
                if shutil.which("ffprobe"):
                    log.warning("not pruning %s/%s: daily video is unreadable (an "
                                "interrupted or failed encode); rebuild it first",
                                cam_dir.name, day_dir.name)
                    continue
                # No ffprobe to check with. Fall back to the old behaviour
                # rather than never reclaiming space on a host without it.
            else:
                floor = max(2, int(0.1 * len(list(day_dir.glob("*.jpg")))))
                if encoded < floor:
                    log.warning("not pruning %s/%s: daily video holds only %d frame(s) "
                                "-- rebuild it before these frames are removed",
                                cam_dir.name, day_dir.name, encoded)
                    continue
            shutil.rmtree(day_dir)
            log.info("pruned snapshots %s/%s", cam_dir.name, day_dir.name)


def run_once(cfg, conditions=None, windows=None, tz=None, due=None):
    """Capture one frame per due camera.

    Each camera is gated on its own daylight window, so a night camera and a
    daytime one can coexist in the same tick. `due` optionally limits the run
    to a subset of camera names (used by the loop for per-camera intervals);
    None means every camera.
    """
    now = local_now(tz)
    capture_cfg = cfg["capture"]
    windows = windows or {}

    # Tags are embedded on every camera's frames, including cameras with
    # events_enabled: false. The opt-out governs capture *rate* and video
    # builds, not metadata — the JPEG comment costs nothing and keeps the
    # frame record complete for the search/filter features built on it.
    tags = sorted(conditions.tags) if conditions else []
    out_root = snapshots_dir(cfg)
    for cam in cfg["cameras"]:
        name = cam["name"]
        if due is not None and name not in due:
            continue
        daylight = windows.get(name)
        if not within_window(now, capture_cfg, daylight):
            log.debug("%s: outside capture window, skipping", name)
            continue

        # In night mode, bucket by the noon-to-noon logical day so a night's
        # evening + following-morning frames share one folder and sort in
        # order. This follows the camera, not the global setting, or a
        # night camera in a daytime setup would still be cut at midnight.
        capture_dt = (now - NIGHT_DAY_SHIFT) if (daylight and daylight.night) else now

        if not cam.get("verify_ssl", True):
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        quarantine = not ptz_at_home(cam, capture_cfg)
        if quarantine:
            log.info("%s: not at home position, quarantining frame", cam["name"])
        for attempt in (1, 2):
            try:
                path, size = take_snapshot(cam, capture_cfg, out_root, capture_dt, quarantine, tags)
                log.info("%s: saved %s (%d KB)", cam["name"], path.name, size // 1024)
                break
            except Exception as exc:
                # requests errors embed the full URL, password included
                msg = str(exc).replace(cam["password"], "***")
                if attempt == 1:
                    log.warning("%s: snapshot failed (%s), retrying", cam["name"], msg)
                    time.sleep(2)
                else:
                    log.error("%s: snapshot failed: %s", cam["name"], msg)
                    # Durable, unlike the log line: the journal is exactly what
                    # stops being reliable during an incident, and a camera that
                    # loses power should still show up in availability after.
                    record_capture_miss(cfg, cam["name"],
                                        classify_capture_failure(exc),
                                        detail=msg, when=now)


def trigger_night_build(config_path, date, camera=None):
    """Launch the daily build for a just-completed night as a detached process,
    so a slow ffmpeg run never stalls capture. build_timelapse handles its own
    logging and failures; a bad build must not take capture down.

    Scoped to one camera: nights end at that camera's own dawn, and the other
    cameras' videos are built on the normal daily schedule."""
    cmd = [sys.executable, str(APP_ROOT / "build_timelapse.py"),
           "daily", "--wait", "--date", date.isoformat()]
    if camera:
        cmd += ["--camera", camera]
    if config_path:
        cmd += ["--config", str(config_path)]
    log.info("%s: night ended — launching build for %s", camera or "all", date)
    try:
        subprocess.Popen(cmd)
    except Exception:
        log.exception("failed to launch night build for %s", date)


def start_mqtt(cfg, tz):
    """Start the Home Assistant publisher thread if mqtt.enabled. Config is read
    once, so MQTT setting changes need a capture restart. Never raises: the HA
    integration must not take capture down. paho-mqtt is only imported (inside
    mqtt_publisher) when this is enabled."""
    if not (cfg.get("mqtt") or {}).get("enabled"):
        return
    try:
        import mqtt_publisher
        mqtt_publisher.ensure_started(lambda: cfg, lambda: tz,
                                      update_check.check_for_update)
    except Exception:
        log.exception("could not start the MQTT publisher")


def loop(cfg, config_path=None):
    configured_interval = cfg["capture"]["interval_seconds"]
    if configured_interval < MIN_INTERVAL_SECONDS:
        log.warning("capture.interval_seconds=%s is below the %ds minimum — using %ds "
                    "(faster polling risks overloading the camera/NVR)",
                    configured_interval, MIN_INTERVAL_SECONDS, MIN_INTERVAL_SECONDS)
    tz = tzinfo_for(events.resolve_timezone(cfg))
    log.info("capture timezone: %s", tz.key if tz is not None else "host system default")
    conditions = Conditions(cfg)

    # One window and one interval per camera, resolved once at startup.
    windows = {cam["name"]: DaylightWindow(cfg, tz, cam) for cam in cfg["cameras"]}
    intervals = {cam["name"]: camera_interval_seconds(cfg, cam, MIN_INTERVAL_SECONDS)
                 for cam in cfg["cameras"]}
    events_on = {cam["name"]: camera_events_enabled(cfg, cam) for cam in cfg["cameras"]}
    for cam in cfg["cameras"]:
        name = cam["name"]
        win = windows[name]
        if win.enabled and (cfg["capture"].get("start_time") or cfg["capture"].get("end_time")):
            log.warning("%s: daylight window is enabled; static start_time/end_time "
                        "are ignored for this camera", name)
        log.info("%s: %s mode, every %ds%s", name,
                 win.mode if win.enabled else "all-day", intervals[name],
                 "" if events_on[name] else " (ignores events: no burst, no event videos)")
    if any(w.night for w in windows.values()):
        log.info("night mode active; each night's video is built ~%d min after "
                 "that camera's window closes at dawn", NIGHT_BUILD_DELAY.seconds // 60)

    start_mqtt(cfg, tz)

    last_prune_day = None
    # Per-camera night-build bookkeeping, keyed by camera name.
    was_in_window = {}
    pending_build = {}
    # Which clock-aligned slot each camera last fired in, so cameras on
    # different intervals stay aligned to the wall clock instead of drifting.
    last_slot = {}
    while True:
        try:
            conditions.refresh()
        except Exception:
            # Weather/ephemeris lookups and the conditions-log write all
            # happen in here, and none are worth losing frames over. Left
            # unguarded, an ENOSPC on that write propagated out of the loop
            # and killed capture outright; systemd restarted it 30s later,
            # it re-detected the same change and crashed again -- a restart
            # loop for as long as the disk stayed full. Frames matter more
            # than tags.
            log.exception("conditions refresh failed; continuing with %s",
                          sorted(conditions.tags) or "no tags")
        # Burst tags (storm/wind/snow) shorten the interval; pick a burst interval
        # that divides the base one so burst frames stay clock-aligned too.
        # Resolved per camera, so a camera that ignores events keeps its own
        # interval while the rest burst.
        effective = {name: conditions.interval(secs, events_on.get(name, True))
                     for name, secs in intervals.items()}
        # Tick at the fastest camera's rate; slower ones simply aren't due yet.
        tick = min(effective.values()) if effective else conditions.interval(MIN_INTERVAL_SECONDS)
        now = time.time()
        time.sleep(tick - (now % tick))

        now = time.time()
        due = set()
        for name, secs in effective.items():
            slot = int(now // secs)
            if last_slot.get(name) != slot:
                last_slot[name] = slot
                due.add(name)
        if due:
            run_once(cfg, conditions, windows, tz, due)

        now_local = local_now(tz)
        for name, win in windows.items():
            if not win.night:
                continue
            # When a camera crosses from its night window into daylight at
            # dawn, that night just finished — schedule its build shortly after.
            in_window = within_window(now_local, cfg["capture"], win)
            if was_in_window.get(name) and not in_window:
                build_date = (now_local - NIGHT_DAY_SHIFT).date()
                build_at = now_local + NIGHT_BUILD_DELAY
                pending_build[name] = (build_date, build_at)
                log.info("%s: night window closed; build for %s scheduled ~%s",
                         name, build_date, build_at.strftime("%H:%M"))
            pending = pending_build.get(name)
            if pending and now_local >= pending[1]:
                trigger_night_build(config_path, pending[0], camera=name)
                pending_build.pop(name, None)
            was_in_window[name] = in_window

        today = local_today(tz)
        if today != last_prune_day:
            prune_old_snapshots(cfg, tz)
            last_prune_day = today


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument("--loop", action="store_true", help="run continuously")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    log.info("ReoLapse capture v%s", APP_VERSION)
    cfg = load_config(args.config)

    # Fail fast and loudly if the sandboxed service can't write to storage
    # (typically: storage.root was changed without re-running upgrade.sh).
    if not check_storage_writable(cfg["storage"]["root"], log):
        sys.exit(1)

    if args.loop:
        loop(cfg, args.config)
    else:
        tz = tzinfo_for(events.resolve_timezone(cfg))
        conditions = Conditions(cfg)
        conditions.refresh()
        windows = {cam["name"]: DaylightWindow(cfg, tz, cam) for cam in cfg["cameras"]}
        run_once(cfg, conditions, windows, tz)
        prune_old_snapshots(cfg, tz)


if __name__ == "__main__":
    main()
