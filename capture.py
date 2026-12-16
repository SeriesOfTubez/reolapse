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
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote, quote_plus

import requests
import urllib3

import control
import events
import update_check
from common import (APP_VERSION, VIDEO_DELETED_MARKER, config_path_or_default,
                    YEARLY_ARCHIVED_MARKER,
                    camera_daylight_config,
                    camera_events_enabled, camera_interval_seconds,
                    CaptureStatus, check_storage_writable, classify_capture_failure,
                    capture_resolution_check, config_signature, daily_retry_attempts, jpeg_size,
                    last_conditions_entry, load_config, local_now, queue_build,
                    local_today, probe_frame_count, read_daily_retries, record_capture_miss,
                    snapshots_dir, tzinfo_for, videos_dir, write_capture_config)
from config_validation import validate_config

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

# The sleep between capture ticks is taken in slices of at most this long, and
# config.yaml's signature is checked after each, so a saved change is picked up
# within about this many seconds whatever the capture interval (RL-26). A fixed
# constant, not a setting: promote it only if someone needs it tuned.
CONFIG_POLL_SECONDS = 5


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
        # Tags from weather/lunar/season only; self.tags is these plus `manual`.
        self.source_tags = {}
        # Live manual events (control.json) as of the last refresh, and the
        # cameras they cover. A manual event does not depend on any tag source.
        self.manual = []
        self.manual_cams = set()
        # {tag: sorted cameras} each tag an on-demand event contributes covers,
        # and {tag: cameras} for tags limited to some cameras (RL-50 D3).
        self.on_demand = {}
        self.scope = {}
        # (frozenset of tags, scope) as last written to the conditions log.
        self._known = None
        self._last_poll = None
        # Last successful result per source, so a failed poll can carry the
        # previous answer forward instead of reading as all-clear.
        self._last_good = {}

    def adopt(self, previous):
        """Carry live state over from the Conditions this one replaces on a
        config reload (RL-26), so an active burst continues and an unchanged tag
        set is not logged again as a change. _last_poll stays unset on purpose:
        the first refresh() polls straight away, so new thresholds apply now
        rather than a poll_minutes later. When weather/lunar/season tagging has
        been turned off, no source tags are carried: refresh() would never clear
        them. What the log last recorded is always carried, so the reload neither
        repeats a line nor leaves a stale tag open in the log."""
        self._known = previous._known
        if self.enabled:
            self.tags = dict(previous.tags)
            self.source_tags = dict(previous.source_tags)
            self._last_good = dict(previous._last_good)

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
        try:
            if self.enabled:
                self._poll_sources()
        finally:
            # A failing weather lookup must not hold back a manual event.
            self._merge_manual()

    def _poll_sources(self):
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
        self.source_tags = tags

    def _merge_manual(self):
        """Fold manual events into the tag set on EVERY pass (not throttled by
        poll_minutes, and independent of the weather/lunar/season switches),
        write the conditions log when the tag set or a tag's camera scope
        changes, then acknowledge the events to the web app."""
        now_epoch = int(time.time())
        raw = control.load(self.cfg)
        live = control.view(raw, now_epoch)["events"]
        self.manual = live

        # Per tag an on-demand event carries: the cameras it covers.
        by_tag = {}
        for e in live:
            by_tag.setdefault(e["tag"], []).append(e)
        covered = {tag: control.covered_cameras(self.cfg, evs) for tag, evs in by_tag.items()}
        covered = {tag: cams for tag, cams in covered.items() if cams}
        self.manual_cams = set().union(*covered.values()) if covered else set()
        self.on_demand = {tag: sorted(cams) for tag, cams in covered.items()}

        participating = {c["name"] for c in self.cfg.get("cameras") or []
                         if isinstance(c, dict) and c.get("name")
                         and camera_events_enabled(self.cfg, c)}
        tags = dict(self.source_tags)
        scope = {}
        for tag, cams in covered.items():
            evs = by_tag[tag]
            reasons = list(dict.fromkeys(e["reason"] for e in evs if e["reason"]))
            opted_out = cams - participating
            if tag in self.source_tags:
                # Also running from a tag source: it applies to every
                # participating camera plus the opted-out cameras an event names.
                joined = [self.source_tags[tag]] + reasons
                if opted_out:
                    scope[tag] = sorted(participating | cams)
            else:
                joined = reasons or ["on-demand event"]
                if opted_out or not any(e["cameras"] is None for e in evs):
                    scope[tag] = sorted(cams)
            tags[tag] = "; ".join(joined)[:255]
        self.tags = tags
        self.scope = scope

        key = (frozenset(tags), tuple(sorted((t, tuple(c)) for t, c in scope.items())),
               tuple(sorted((t, tuple(c)) for t, c in self.on_demand.items())))
        if key != self._known and self._worth_logging(tags):
            now = dt.datetime.now()
            log.info("conditions now: %s", sorted(self.tags) or "clear")
            self.log_dir.mkdir(parents=True, exist_ok=True)
            entry = {"ts": now.strftime("%Y-%m-%d %H:%M:%S"),
                     "tags": sorted(self.tags), "detail": self.tags}
            if scope:
                entry["scope"] = scope
            if self.on_demand:
                entry["on_demand"] = self.on_demand
            with open(self.log_dir / f"{now:%Y-%m-%d}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
            # Only now is the change actually recorded. Marking it known
            # before the write meant a failed write (a full disk) lost the
            # change for good: the next poll saw no difference and never
            # retried, so a storm could begin and end with nothing in the
            # log to rebuild its event clip from.
            self._known = key
        elif key != self._known:
            self._known = key

        if control.needs_housekeeping(raw, now_epoch):
            try:
                control.mark_applied(self.cfg, [e["id"] for e in live if e["applied"] is None],
                                     now_epoch)
            except Exception as exc:
                log.warning("could not update %s (%s); will retry", control.CONTROL_FILE, exc)

    def _worth_logging(self, tags):
        """Whether a change should reach the conditions log. With tagging on,
        always (as before). With every tag source off, only when manual events
        are involved: a first look finding nothing to say writes nothing, but a
        manual tag left open in the log by an earlier run (an event that ended
        while capture was stopped) is closed with a line."""
        if self.enabled or tags or self._known is not None:
            return True
        last = last_conditions_entry(self.cfg["storage"]["root"])
        return bool(last and (control.MANUAL_TAG in last["tags"] or last.get("on_demand")))

    def tags_for(self, camera):
        """The tags that apply to `camera`: a tag limited to some cameras (a
        scope, or a tag only an on-demand event contributes) only if listed."""
        out = []
        for tag in sorted(self.tags):
            limited = self.scope.get(tag)
            if limited is None and tag in self.on_demand and tag not in self.source_tags:
                limited = self.on_demand[tag]
            if limited is None or camera in limited:
                out.append(tag)
        return out

    def interval(self, base_seconds, events_enabled=True, camera=None):
        """The effective interval for one camera: shortened to the burst
        interval while a burst tag is active, otherwise its base interval.

        A camera with events_enabled: false never bursts for the weather, since
        the weather isn't visible from it. An on-demand event always bursts the
        cameras it covers, opted-out ones included when the event names them
        (RL-50), whatever tag it carries and whether or not that tag is among
        events.burst_tags: that is its purpose. It never counts as a burst for
        a camera it does not cover. With no `camera`, any live on-demand event
        counts."""
        covered = bool(self.manual_cams) if camera is None else camera in self.manual_cams
        burst = self.wcfg.get("burst_interval_seconds", 10)
        if covered:
            return max(MIN_INTERVAL_SECONDS, burst)
        if not events_enabled:
            return base_seconds
        burst_tags = set(events.effective_tags(self.cfg, "burst_tags"))
        active = set(self.tags) if camera is None else set(self.tags_for(camera))
        if camera is None:
            active -= {t for t in self.on_demand if t not in self.source_tags}
        if burst_tags & (active - {control.MANUAL_TAG}):
            return max(MIN_INTERVAL_SECONDS, burst)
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


def redact_password(text, password) -> str:
    """A requests error's text embeds the request URL, and the camera API takes
    the password as a query parameter, so it is in there: raw, or URL-encoded
    (quote_plus is what requests uses for params). Replace every form."""
    text = str(text)
    if not password:
        return text
    for form in {password, quote_plus(password), quote(password, safe="")}:
        text = text.replace(form, "***")
    return text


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
        log.warning("%s: PTZ position check failed (%s); keeping frame",
                    cam["name"], redact_password(exc, cam.get("password")))
        return True
    tol = home.get("tolerance", 10)
    pan, tilt = pos.get("Ppos"), pos.get("Tpos")
    if pan is not None and abs(pan - home["pan"]) > tol:
        return False
    if tilt is not None and "tilt" in home and abs(tilt - home["tilt"]) > tol:
        return False
    return True


def fetch_snapshot(cam, capture_cfg) -> bytes:
    """One Snap from the camera or NVR channel; the JPEG bytes."""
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
    return data


# --- Snapshot resolution check (RL-46) ---------------------------------------
# A Reolink device answers Snap at its main-stream resolution, but now and then
# returns a sub-stream-sized frame instead. One such frame in a day's sequence
# is what broke the daily build (#73). Capture asks the device what its main
# stream is (GetEnc) and sets aside any snapshot that disagrees.
OFFSIZE_DIR = "offsize"
_STREAM_SIZE_RE = re.compile(r"^(\d{2,5})\*(\d{2,5})$")
SNAP_RETRY_PAUSE_SECONDS = 2


def parse_stream_size(text):
    """(w, h) from GetEnc's "3840*2160", else None."""
    m = _STREAM_SIZE_RE.match(text) if isinstance(text, str) else None
    return (int(m.group(1)), int(m.group(2))) if m else None


class ExpectedSize:
    """What one camera's GetEnc said: the main stream's size (what Snap should
    return) and the sub stream's (only used to word the warning)."""

    def __init__(self, main, sub=None):
        self.main, self.sub = main, sub


def query_expected_size(cam, capture_cfg):
    """GetEnc for this camera's own channel: an ExpectedSize, or an exception.

    Works the same for a camera connected directly and for an NVR channel: the
    request goes to api_url(cam) with cam's channel, exactly as take_snapshot's
    Snap does, never to a separate address. A non-zero `code` or a missing
    field raises."""
    resp = requests.post(
        api_url(cam),
        params={"cmd": "GetEnc", "user": cam["username"], "password": cam["password"]},
        json=[{"cmd": "GetEnc", "action": 0, "param": {"channel": cam.get("channel", 0)}}],
        timeout=capture_cfg.get("timeout_seconds", 15),
        verify=cam.get("verify_ssl", True),
    )
    resp.raise_for_status()
    reply = resp.json()[0]
    if reply.get("code") != 0:
        raise RuntimeError(f"GetEnc answered with code {reply.get('code')!r}")
    enc = reply["value"]["Enc"]
    main = parse_stream_size(enc["mainStream"]["size"])
    if main is None:
        raise RuntimeError("GetEnc has no usable mainStream size")
    return ExpectedSize(main, parse_stream_size((enc.get("subStream") or {}).get("size")))


def load_expected_sizes(cfg):
    """{camera name: ExpectedSize} for the cameras whose size could be read.
    Empty when capture.resolution_check is off. A camera whose query fails is
    left out, so its check is off until the next start or reload, with one
    warning (fail open, like ptz_at_home). Reolink only: this is the seam for
    other camera sources (RL-38), which have no GetEnc and so no check."""
    if not capture_resolution_check(cfg, warn=log.warning):
        return {}
    out = {}
    for cam in cfg["cameras"]:
        try:
            out[cam["name"]] = query_expected_size(cam, cfg["capture"])
        except Exception as exc:
            log.warning("%s: could not read the camera's stream sizes (%s); the snapshot "
                        "resolution check is off for it until capture restarts or reloads",
                        cam["name"], redact_password(exc, cam.get("password")))
    return out


def _settings_changed(cam, capture_cfg, expected, size):
    """Re-ask the camera: True (and `expected` updated) when its main stream now
    is `size`, i.e. someone changed the resolution in the camera's settings."""
    try:
        fresh = query_expected_size(cam, capture_cfg)
    except Exception as exc:
        log.debug("%s: GetEnc re-check failed: %s", cam["name"],
                  redact_password(exc, cam.get("password")))
        return False
    if size is not None and fresh.main == size:
        log.info("%s: the camera's main stream is now %dx%d (was %dx%d); using that as "
                 "the expected snapshot size", cam["name"], size[0], size[1], *expected.main)
        expected.main, expected.sub = fresh.main, fresh.sub
        return True
    return False


def take_snapshot(cam, capture_cfg, out_root, now, quarantine=False, tags=None, expected=None):
    """Fetch and save one snapshot; (path, bytes). With `expected` (an
    ExpectedSize) the frame's size is checked against it: a mismatch is
    re-checked against the camera's settings, then the Snap is retried once,
    and a frame that is still the wrong size is saved under <day>/offsize/
    instead (kept, excluded from builds, pruned with the day)."""
    data = fetch_snapshot(cam, capture_cfg)
    subdir = None
    if expected is not None and not quarantine:
        size = jpeg_size(data)
        if size != expected.main and not _settings_changed(cam, capture_cfg, expected, size):
            time.sleep(SNAP_RETRY_PAUSE_SECONDS)
            data = fetch_snapshot(cam, capture_cfg)
            size = jpeg_size(data)
            if size != expected.main:
                subdir = OFFSIZE_DIR
                got = f"{size[0]}x{size[1]}" if size else "an unreadable size"
                log.warning("%s: snapshot is %s, camera is set to %dx%d%s \u2014 kept in %s/",
                            cam["name"], got, expected.main[0], expected.main[1],
                            " (that is its sub-stream size)" if size and size == expected.sub else "",
                            OFFSIZE_DIR)
    if tags:
        data = jpeg_with_comment(data, {"tags": tags})

    day_dir = out_root / cam["name"] / now.strftime("%Y-%m-%d")
    if quarantine:
        # Off-position frames are kept but excluded from video builds
        # (which only read *.jpg directly inside the day folder).
        day_dir = day_dir / "offposition"
    elif subdir:
        day_dir = day_dir / subdir      # same mechanism: kept, not built, pruned with the day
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
                why = ("past video retention, yearly frames archived"
                       if (day_dir / YEARLY_ARCHIVED_MARKER).exists() else
                       "its daily video was deleted from the Videos page"
                       if (day_dir / VIDEO_DELETED_MARKER).exists() else None)
                if why:
                    # By design no daily video will exist for this day: the
                    # nightly maintenance archived its yearly frames (past
                    # retention), or someone deleted the video.
                    log.info("pruning %s/%s: %s", cam_dir.name, day_dir.name, why)
                    shutil.rmtree(day_dir)
                    log.info("pruned snapshots %s/%s", cam_dir.name, day_dir.name)
                    continue
                tries = read_daily_retries(cfg).get(f"{cam_dir.name}/{day_dir.name}", 0)
                limit = daily_retry_attempts(cfg)
                if tries >= limit:
                    log.warning(
                        "not pruning %s/%s: daily video was never built (gave up after %d "
                        "retries; rebuild it from the Capture health tab)",
                        cam_dir.name, day_dir.name, tries)
                else:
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


def run_once(cfg, conditions=None, windows=None, tz=None, due=None, sizes=None, status=None):
    """Capture one frame per due camera.

    Each camera is gated on its own daylight window, so a night camera and a
    daytime one can coexist in the same tick. `due` optionally limits the run
    to a subset of camera names (used by the loop for per-camera intervals);
    None means every camera. `sizes` is {camera: ExpectedSize} from
    load_expected_sizes: a camera in it has its snapshots' resolution checked.
    `status` is a common.CaptureStatus (RL-56): told once per camera whether the
    frame saved or why it did not, on state changes only.
    """
    now = local_now(tz)
    capture_cfg = cfg["capture"]
    windows = windows or {}

    # Tags are embedded on every camera's frames, including cameras with
    # events_enabled: false. The opt-out governs capture *rate* and video
    # builds, not metadata — the JPEG comment costs nothing and keeps the
    # frame record complete for the search/filter features built on it.
    tags = sorted(conditions.tags) if conditions else []
    tags_for = getattr(conditions, "tags_for", None)
    out_root = snapshots_dir(cfg)
    # Read fresh on every run, not from the last refresh: a pause asked for in
    # the last slice before a tick must still stop that tick's frame.
    try:
        paused = control.paused_cameras(cfg)
    except Exception:
        log.exception("could not read the pause state; capturing normally")
        paused = set()
    for cam in cfg["cameras"]:
        name = cam["name"]
        if due is not None and name not in due:
            continue
        # A pause is not an incident: skipped BEFORE any network call and with
        # no capture-miss record, so it never raises a "camera down" banner.
        if name in paused:
            log.debug("%s: paused, skipping", name)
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
                # A tag an on-demand event contributes is on the frames of the
                # cameras that event covers only (RL-50).
                cam_tags = tags_for(name) if callable(tags_for) else tags
                extra = {"expected": sizes[name]} if sizes and name in sizes else {}
                path, size = take_snapshot(cam, capture_cfg, out_root, capture_dt, quarantine,
                                           cam_tags, **extra)
                if path.parent.name == OFFSIZE_DIR:
                    # take_snapshot already warned. The frame is not usable, so for
                    # availability this is a miss, with its own reason.
                    record_capture_miss(cfg, name, "wrong_size",
                                        detail=f"kept in {OFFSIZE_DIR}/ ({path.name})", when=now)
                    if status is not None:
                        status.ok(name)       # the frame did reach the disk
                    break
                log.info("%s: saved %s (%d KB)", cam["name"], path.name, size // 1024)
                if status is not None:
                    status.ok(name)
                break
            except Exception as exc:
                # requests errors embed the full URL, password included
                msg = redact_password(exc, cam.get("password"))
                if attempt == 1:
                    log.warning("%s: snapshot failed (%s), retrying", cam["name"], msg)
                    time.sleep(2)
                else:
                    log.error("%s: snapshot failed: %s", cam["name"], msg)
                    # Durable, unlike the log line: the journal is exactly what
                    # stops being reliable during an incident, and a camera that
                    # loses power should still show up in availability after.
                    reason = classify_capture_failure(exc)
                    record_capture_miss(cfg, cam["name"], reason, detail=msg, when=now)
                    # Where a full disk cannot stop it (the line above cannot
                    # append when there is no space): the camera reads "Can't
                    # save" on Home instead of "Offline".
                    if status is not None:
                        status.failed(name, reason, exc, msg, when=now)


def trigger_night_build(cfg, date, camera=None):
    """Queue the daily build for a just-completed night (RL-45). Capture does not
    run the encode itself: it drops a request into <storage root>/build_requests/
    and the build runner (the only process with the GPU) picks it up, so a slow
    ffmpeg run never stalls capture. A queueing failure is logged and must not
    take capture down.

    Scoped to one camera: nights end at that camera's own dawn, and the other
    cameras' videos are built on the normal daily schedule."""
    log.info("%s: night ended \u2014 queueing the build for %s", camera or "all", date)
    try:
        queue_build(cfg, source="capture", kind="daily", date=date.isoformat(), camera=camera)
    except Exception:
        log.exception("failed to queue the night build for %s", date)


def start_mqtt(cfg, tz, get_cfg=None, get_tz=None):
    """Start the Home Assistant publisher thread if mqtt.enabled. `get_cfg` and
    `get_tz` let the loop hand the publisher the CURRENT config after a live
    reload (RL-26); without them it keeps the dict it was given. Never raises:
    the HA integration must not take capture down. paho-mqtt is only imported
    (inside mqtt_publisher) when this is enabled."""
    if not (cfg.get("mqtt") or {}).get("enabled"):
        return
    try:
        import mqtt_publisher
        mqtt_publisher.ensure_started(get_cfg or (lambda: cfg), get_tz or (lambda: tz),
                                      update_check.check_for_update)
    except Exception:
        log.exception("could not start the MQTT publisher")


def stop_mqtt():
    """Stop the publisher if one is running (publishes offline first). Never
    raises, and never imports mqtt_publisher when MQTT was never started."""
    if "mqtt_publisher" not in sys.modules:
        return
    try:
        sys.modules["mqtt_publisher"].stop_instance()
    except Exception:
        log.exception("could not stop the MQTT publisher")


class Runtime:
    """Everything capture derives from one loaded config: the timezone, the
    weather/astronomy tracker, and per-camera window, interval and event
    opt-out. Startup and every live reload build one through build_runtime(),
    so there is a single code path for "config in, working state out"."""

    def __init__(self, cfg, tz, conditions, windows, intervals, events_on):
        self.cfg = cfg
        self.tz = tz
        self.conditions = conditions
        self.windows = windows
        self.intervals = intervals
        self.events_on = events_on
        # {camera: ExpectedSize} for the snapshot resolution check (RL-46); filled
        # at capture start and after each reload by load_expected_sizes.
        self.sizes = {}

    @property
    def tz_key(self):
        return getattr(self.tz, "key", None)


def build_runtime(cfg):
    configured_interval = cfg["capture"]["interval_seconds"]
    if configured_interval < MIN_INTERVAL_SECONDS:
        log.warning("capture.interval_seconds=%s is below the %ds minimum — using %ds "
                    "(faster polling risks overloading the camera/NVR)",
                    configured_interval, MIN_INTERVAL_SECONDS, MIN_INTERVAL_SECONDS)
    tz = tzinfo_for(events.resolve_timezone(cfg))
    log.info("capture timezone: %s", tz.key if tz is not None else "host system default")
    conditions = Conditions(cfg)

    # One window and one interval per camera, resolved once per (re)load.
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
                 "" if events_on[name] else " (ignores weather events)")
    if any(w.night for w in windows.values()):
        log.info("night mode active; each night's video is built ~%d min after "
                 "that camera's window closes at dawn", NIGHT_BUILD_DELAY.seconds // 60)
    return Runtime(cfg, tz, conditions, windows, intervals, events_on)


class LoopState:
    """What the loop carries between ticks, and across a config reload."""

    def __init__(self, rt):
        self.rt = rt
        self.last_prune_day = None
        # Per-camera night-build bookkeeping, keyed by camera name.
        self.was_in_window = {}
        self.pending_build = {}
        # Which clock-aligned slot each camera last fired in, so cameras on
        # different intervals stay aligned to the wall clock instead of drifting.
        self.last_slot = {}
        # RL-56: why a frame could not be saved, kept in a preallocated file.
        self.status = CaptureStatus(rt.cfg, [c["name"] for c in rt.cfg["cameras"]])


class ConfigWatcher:
    """Notices config.yaml changing on disk, the same way the web app does:
    by (mtime_ns, size, inode) signature. A file that fails to load or to
    validate is logged once and not retried until the file changes again."""

    def __init__(self, path, signature):
        self.path = Path(path).resolve()
        self.sig = signature
        self.bad_sig = None

    def poll(self):
        """(new_cfg, signature) when the file changed and loaded cleanly, else
        None. Does not adopt the signature: reload_config calls accept() or
        reject() once it knows whether the new config could be built."""
        sig = config_signature(self.path)
        if sig is None or sig in (self.sig, self.bad_sig):
            return None
        try:
            # load_config takes the shared flock, so a save in progress is waited
            # for rather than read half-written. SystemExit is how it reports a
            # missing file or an unset ${VAR}.
            new_cfg = load_config(str(self.path), validate=validate_config)
        except (Exception, SystemExit) as exc:
            self.reject(sig, exc)
            return None
        return new_cfg, sig

    def accept(self, sig):
        self.sig, self.bad_sig = sig, None

    def reject(self, sig, exc):
        self.bad_sig = sig
        log.error("config.yaml changed on disk but could not be used; keeping the "
                  "previous config until it is fixed: %s", exc)


class ControlWatcher:
    """Notices control.json changing (a manual event started or stopped, a
    camera paused or resumed), by (mtime_ns, size, inode) signature, and notices
    the moment an event or pause is due to end, so capture reacts within one
    CONFIG_POLL_SECONDS slice instead of at the next tick. Like try_reload, it
    never raises."""

    def __init__(self):
        self.sig = None
        self.deadline = None      # epoch of the next expiry/resume we know of

    @staticmethod
    def _signature(cfg):
        try:
            st = control.control_path(cfg).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def prime(self, cfg):
        """Remember what the file looks like now. Called BEFORE the refresh
        reads it: a write landing in between then shows up as a change rather
        than being lost."""
        self.sig = self._signature(cfg)
        state = control.load(cfg)
        ends = [e["expires"] for e in state["events"]]
        ends += [p["until"] for p in state["paused"].values() if p["until"] is not None]
        # Only ends still ahead: one already past is dealt with by the refresh
        # that follows, which drops it from the file.
        now = time.time()
        ends = [t for t in ends if t > now]
        self.deadline = min(ends) if ends else None

    def changed(self, cfg, now=None):
        now = time.time() if now is None else now
        if self.deadline is not None and now >= self.deadline:
            return True
        return self._signature(cfg) != self.sig


def try_control(state, ctl):
    try:
        return ctl.changed(state.rt.cfg)
    except Exception:
        log.exception("control check failed unexpectedly; carrying on")
        return False


def changed_sections(old_cfg, new_cfg):
    """Top-level config sections whose contents differ."""
    return sorted(k for k in set(old_cfg) | set(new_cfg)
                  if old_cfg.get(k) != new_cfg.get(k))


def mqtt_needs_restart(old_rt, new_rt):
    """The publisher is restarted only when something it is built from changed:
    the mqtt section, the camera list, or the timezone. A threshold or interval
    change leaves the connection alone."""
    names = lambda rt: [c.get("name") for c in rt.cfg["cameras"]]  # noqa: E731
    return (old_rt.cfg.get("mqtt") != new_rt.cfg.get("mqtt")
            or names(old_rt) != names(new_rt)
            or old_rt.tz_key != new_rt.tz_key)


def refresh_conditions(conditions):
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


def reload_config(state, watcher):
    """If config.yaml changed and is usable, switch the loop to it. Returns True
    when the runtime was replaced. Never raises: a bad edit must not stop
    capture, so the previous runtime stays in force."""
    loaded = watcher.poll()
    if loaded is None:
        return False
    new_cfg, sig = loaded
    old = state.rt

    # storage.root is the one thing that cannot change under a running capture:
    # the systemd sandbox only allows writes to the root installed with, and
    # changing it needs upgrade.sh. Keep the old root, say so, and record it.
    root_pending = new_cfg["storage"]["root"] != old.cfg["storage"]["root"]
    if root_pending:
        log.warning("storage.root changed to %s, but capture keeps using %s until "
                    "upgrade.sh is run and capture is restarted",
                    new_cfg["storage"]["root"], old.cfg["storage"]["root"])
        new_cfg["storage"]["root"] = old.cfg["storage"]["root"]
    changed = changed_sections(old.cfg, new_cfg)

    try:
        new_rt = build_runtime(new_cfg)
    except Exception as exc:
        watcher.reject(sig, exc)
        return False
    watcher.accept(sig)

    new_rt.conditions.adopt(old.conditions)
    new_rt.sizes = load_expected_sizes(new_rt.cfg)     # the cameras' settings may have changed
    state.rt = new_rt
    state.status.reconfigure([c["name"] for c in new_rt.cfg["cameras"]])

    # Per-camera state survives for cameras that still exist (by name).
    names = set(new_rt.windows)
    for name in sorted(set(state.pending_build) - names):
        log.warning("%s: camera removed from config; its pending night build for %s "
                    "is dropped", name, state.pending_build[name][0])
    for table in (state.last_slot, state.was_in_window, state.pending_build):
        for name in set(table) - names:
            del table[name]
    # A camera that left night mode must not carry a stale "was in window" flag
    # into a later switch back, or it would schedule a build for a night that
    # never closed. (Its pending build, if any, still fires: see the loop.)
    for name, win in new_rt.windows.items():
        if not win.night:
            state.was_in_window.pop(name, None)

    log.info("config reloaded: %s", ", ".join(changed) or "no section changed")

    if mqtt_needs_restart(old, new_rt):
        if (old.cfg.get("mqtt") or {}).get("enabled"):
            stop_mqtt()
        start_mqtt(new_rt.cfg, new_rt.tz, lambda: state.rt.cfg, lambda: state.rt.tz)

    write_capture_config(new_rt.cfg, sig, changed, event="reload",
                         storage_root_pending_restart=root_pending)
    # Apply new thresholds now, not at the next poll.
    refresh_conditions(new_rt.conditions)
    return True


def try_reload(state, watcher):
    """reload_config as the loop's wait callback: True if the runtime changed.
    Anything unexpected is logged and swallowed; capture must keep running."""
    before = state.rt
    try:
        return reload_config(state, watcher)
    except Exception:
        log.exception("config reload failed unexpectedly; carrying on")
        return state.rt is not before


def wait_for_next_tick(tick, check):
    """Sleep to the next wall-clock multiple of `tick`, in slices of at most
    CONFIG_POLL_SECONDS, calling check() before each slice. Returns True if
    check() asked to stop early (a reload happened), False on reaching the
    tick. The target is fixed up front, so slicing never shifts when frames are
    taken. There is no check once the tick is due: a capture must not be lost
    to a reload. A change landing in that last slice is picked up at the start
    of the next wait, straight after the capture."""
    now = time.time()
    target = now + (tick - now % tick)
    while True:
        remaining = target - time.time()
        if remaining <= 0:
            return False
        if check():
            return True
        time.sleep(min(CONFIG_POLL_SECONDS, remaining))


def loop(cfg, config_path=None, signature=None):
    rt = build_runtime(cfg)
    state = LoopState(rt)
    # `signature` is the file's signature from BEFORE main() loaded it, so an
    # edit landing between that load and here is still noticed.
    config_path = config_path or config_path_or_default()
    watcher = ConfigWatcher(config_path,
                            signature if signature is not None
                            else config_signature(Path(config_path).resolve()))
    start_mqtt(rt.cfg, rt.tz, lambda: state.rt.cfg, lambda: state.rt.tz)
    write_capture_config(rt.cfg, watcher.sig, [], event="startup")
    ctl = ControlWatcher()
    rt.sizes = load_expected_sizes(rt.cfg)

    while True:
        rt = state.rt
        try:
            ctl.prime(rt.cfg)
        except Exception:
            log.exception("could not read the control state; carrying on")
        refresh_conditions(rt.conditions)
        # Burst tags (storm/wind/snow) shorten the interval; pick a burst interval
        # that divides the base one so burst frames stay clock-aligned too.
        # Resolved per camera, so a camera that ignores events keeps its own
        # interval while the rest burst.
        effective = {name: rt.conditions.interval(secs, rt.events_on.get(name, True), name)
                     for name, secs in rt.intervals.items()}
        # Tick at the fastest camera's rate; slower ones simply aren't due yet.
        tick = min(effective.values()) if effective else rt.conditions.interval(MIN_INTERVAL_SECONDS)
        if wait_for_next_tick(tick, lambda: try_reload(state, watcher) or try_control(state, ctl)):
            continue  # new config: recompute intervals and tick from it

        now = time.time()
        due = set()
        for name, secs in effective.items():
            slot = int(now // secs)
            if state.last_slot.get(name) != slot:
                state.last_slot[name] = slot
                due.add(name)
        if due:
            run_once(rt.cfg, rt.conditions, rt.windows, rt.tz, due, rt.sizes, status=state.status)

        now_local = local_now(rt.tz)
        for name, win in rt.windows.items():
            if win.night:
                # When a camera crosses from its night window into daylight at
                # dawn, that night just finished — schedule its build shortly after.
                in_window = within_window(now_local, rt.cfg["capture"], win)
                if state.was_in_window.get(name) and not in_window:
                    build_date = (now_local - NIGHT_DAY_SHIFT).date()
                    build_at = now_local + NIGHT_BUILD_DELAY
                    state.pending_build[name] = (build_date, build_at)
                    log.info("%s: night window closed; build for %s scheduled ~%s",
                             name, build_date, build_at.strftime("%H:%M"))
            pending = state.pending_build.get(name)
            if pending and now_local >= pending[1]:
                trigger_night_build(rt.cfg, pending[0], camera=name)
                state.pending_build.pop(name, None)
            if win.night:
                state.was_in_window[name] = in_window

        today = local_today(rt.tz)
        if today != state.last_prune_day:
            prune_old_snapshots(rt.cfg, rt.tz)
            state.last_prune_day = today


def load_startup_config(config_path=None):
    """Load the config capture starts on. Startup never refuses a config (that
    would stop capture after an upgrade), but it runs the same validate_config
    the live reload uses and warns about every problem now: otherwise a config
    that fails validation would start fine and then silently refuse every
    later edit (RL-26)."""
    problems = []
    cfg = load_config(config_path, validate=lambda raw: problems.extend(validate_config(raw)) or [])
    if problems:
        log.warning("config.yaml has %d problem(s). Capture runs on it, but live reloads "
                    "are refused until they are fixed: %s", len(problems), "; ".join(problems))
    return cfg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None, help="path to config/config.yaml")
    parser.add_argument("--loop", action="store_true", help="run continuously")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    log.info("ReoLapse capture v%s", APP_VERSION)
    # Taken before the load: an edit landing in between is then noticed as a
    # change by the loop rather than lost.
    config_path = config_path_or_default(args.config, log)
    signature = config_signature(config_path.resolve())
    cfg = load_startup_config(config_path)

    # Fail fast and loudly if the sandboxed service can't write to storage
    # (typically: storage.root was changed without re-running upgrade.sh).
    if not check_storage_writable(cfg["storage"]["root"], log):
        sys.exit(1)

    if args.loop:
        loop(cfg, config_path, signature)
    else:
        tz = tzinfo_for(events.resolve_timezone(cfg))
        conditions = Conditions(cfg)
        conditions.refresh()
        windows = {cam["name"]: DaylightWindow(cfg, tz, cam) for cam in cfg["cameras"]}
        run_once(cfg, conditions, windows, tz, sizes=load_expected_sizes(cfg))
        prune_old_snapshots(cfg, tz)


if __name__ == "__main__":
    main()
