#!/usr/bin/env python3
"""Per-camera capture availability: how many frames a day should have held,
how many it actually holds, and where the gaps fall.

Deliberately reconstructed from what is on disk rather than from a running
counter. That way history predating any of this still reports, and a capture
process that crashed or was restarted cannot quietly zero the numbers. The
miss log (common.record_capture_miss) adds *why* frames are missing; the
frames themselves establish *that* they are.
"""

import datetime as dt
import hashlib
import json
import logging
import os

import control
from common import (camera_daylight_config, camera_interval_seconds, newest_frame,
                    probe_frame_count, read_capture_misses, read_capture_status,
                    snapshots_dir, videos_dir)

log = logging.getLogger("availability")

# Night folders bucket noon-to-noon, so one night lands in one folder.
NIGHT_DAY_SHIFT = dt.timedelta(hours=12)
# Spacing wider than this many intervals counts as a gap rather than jitter.
GAP_FACTOR = 1.5


def expected_ticks(cfg, cam, date, tz=None, now=None, as_bounds=False):
    """How many frames this camera was scheduled to capture for `date`.

    With as_bounds, returns (count, first_sec, last_sec) instead -- the
    seconds-of-day of the first and last scheduled tick, which find_gaps needs
    to see an outage that runs to the end of the day.

    Ticks inside a paused span (control_log.jsonl) are not expected either.

    Each candidate tick is gated through capture.within_window, so a daylight-
    or night-limited camera is measured against its own schedule instead of the
    wall clock -- otherwise a night camera reads as permanently 50% down.

    The denominator is the camera's *base* interval. Burst tags shorten the
    interval during a storm, which only ever adds frames, so a stormy day can
    land slightly over 100%; callers clamp it. Sizing the denominator by burst
    would mean reconstructing every burst span, and would get *less* accurate
    exactly when the conditions log has holes in it.
    """
    # Imported here, not at module scope: capture.py owns the window logic and
    # imports common, so a top-level import would be circular.
    import capture

    interval = camera_interval_seconds(cfg, cam)
    if interval <= 0:
        return 0
    daylight = capture.DaylightWindow(cfg, tz, cam)
    start = dt.datetime.combine(date, dt.time.min)
    end = start + dt.timedelta(days=1)
    if daylight.night:
        start += NIGHT_DAY_SHIFT
        end += NIGHT_DAY_SHIFT
    if now is not None and end > now:
        end = now          # today is only partly over
    if end <= start:
        return 0

    # A paused interval is not "expected": the owner asked for no frames, so a
    # paused day must not read as an outage.
    paused = control.pause_spans(cfg, cam["name"], start, end, tz)
    ticks = []
    step = dt.timedelta(seconds=interval)
    tick = start
    while tick < end:
        if (capture.within_window(tick, cfg["capture"], daylight)
                and not any(lo <= tick < hi for lo, hi in paused)):
            ticks.append(tick)
        tick += step
    if not as_bounds:
        return len(ticks)
    if not ticks:
        return len(ticks), None, None
    # Seconds-of-day, to line up with the HHMMSS frame names. Skipped for night
    # cameras: their folder spans noon to noon, so a scheduled window crosses
    # midnight and these bounds would be nonsense.
    if daylight.night:
        return len(ticks), None, None
    first = ticks[0].hour * 3600 + ticks[0].minute * 60 + ticks[0].second
    last = ticks[-1].hour * 3600 + ticks[-1].minute * 60 + ticks[-1].second
    return len(ticks), first, last


def frame_seconds(day_dir):
    """Seconds-of-day for every frame in a day folder, from its HHMMSS name."""
    out = []
    for path in day_dir.glob("*.jpg"):
        stem = path.stem
        if len(stem) != 6 or not stem.isdigit():
            continue
        out.append(int(stem[0:2]) * 3600 + int(stem[2:4]) * 60 + int(stem[4:6]))
    out.sort()
    return out


def find_gaps(times, interval, start_sec=None, end_sec=None):
    """Stretches with no frames, as {start, end, missed} in seconds-of-day.

    Derived from the frames themselves, so it reconstructs gaps from before any
    miss logging existed -- including the ones a full disk produced.

    start_sec/end_sec bound the scheduled window. They matter more than they
    look: without them only gaps *between* two frames are visible, so a camera
    that dies and never comes back -- the most common real failure, and exactly
    what a full disk causes -- reports no gap at all, because there is no later
    frame to measure against. Same for a day that starts late.
    """
    if interval <= 0:
        return []
    threshold = interval * GAP_FACTOR
    gaps = []

    def add(start, end):
        gaps.append({"start": start, "end": end,
                     "missed": max(1, int(round((end - start) / interval)))})

    if not times:
        if start_sec is not None and end_sec is not None and end_sec > start_sec:
            add(start_sec, end_sec)
        return gaps

    if start_sec is not None and times[0] - start_sec > threshold:
        add(start_sec, times[0])
    for earlier, later in zip(times, times[1:]):
        span = later - earlier
        if span > threshold:
            gaps.append({"start": earlier + interval, "end": later,
                         "missed": max(1, int(round(span / interval)) - 1)})
    if end_sec is not None and end_sec - times[-1] > threshold:
        add(times[-1] + interval, end_sec)
    return gaps


def paused_second_ranges(cfg, cam, date, tz=None):
    """Paused spans for `cam` on `date` as seconds-of-day ranges, matching the
    HHMMSS frame names. A span that crosses midnight (a night folder runs noon
    to noon) is split in two."""
    start = dt.datetime.combine(date, dt.time.min)
    end = start + dt.timedelta(days=1)
    import capture
    if capture.DaylightWindow(cfg, tz, cam).night:
        start += NIGHT_DAY_SHIFT
        end += NIGHT_DAY_SHIFT
    out = []
    for lo, hi in control.pause_spans(cfg, cam["name"], start, end, tz):
        a = lo.hour * 3600 + lo.minute * 60 + lo.second
        b = a + int((hi - lo).total_seconds())
        if b > 86400:
            out += [(a, 86400), (0, b - 86400)]
        else:
            out.append((a, b))
    return out


def subtract_ranges(gaps, ranges, interval):
    """`gaps` with the seconds-of-day `ranges` cut out. A piece shorter than
    the gap threshold is jitter, not a gap, so it is dropped."""
    if not ranges:
        return gaps
    threshold = interval * GAP_FACTOR
    out = []
    for gap in gaps:
        pieces = [(gap["start"], gap["end"])]
        for lo, hi in ranges:
            nxt = []
            for a, b in pieces:
                if hi <= a or lo >= b:
                    nxt.append((a, b))
                    continue
                if lo > a:
                    nxt.append((a, lo))
                if hi < b:
                    nxt.append((hi, b))
            pieces = nxt
        for a, b in pieces:
            if b - a > threshold:
                out.append({"start": a, "end": b,
                            "missed": max(1, int(round((b - a) / interval)))})
    return out


def hourly_misses(gaps, interval):
    """Missing frames bucketed by the hour they should have landed in."""
    hours = [0] * 24
    if interval <= 0:
        return hours
    for gap in gaps:
        tick = gap["start"]
        while tick < gap["end"]:
            hour = int(tick // 3600)
            if 0 <= hour < 24:
                hours[hour] += 1
            tick += interval
    return hours


def camera_day_report(cfg, cam, date, tz=None, now=None, misses=None):
    """Availability for one camera on one local date."""
    if misses is None:
        misses = read_capture_misses(cfg, date)
    name = cam["name"]
    interval = camera_interval_seconds(cfg, cam)
    expected, first_sec, last_sec = expected_ticks(
        cfg, cam, date, tz, now, as_bounds=True)
    day_dir = snapshots_dir(cfg) / name / date.isoformat()
    video = videos_dir(cfg) / name / "daily" / (date.isoformat() + ".mp4")

    gaps, hours, source = [], [0] * 24, "frames"
    on_schedule = missed = None
    if day_dir.is_dir():
        times = frame_seconds(day_dir)
        captured = len(times)
        gaps = find_gaps(times, interval, first_sec, last_sec)
        gaps = subtract_ranges(gaps, paused_second_ranges(cfg, cam, date, tz), interval)
        hours = hourly_misses(gaps, interval)
        # Scheduled slots covered, not frames: burst capture (10 s in snow
        # against a 60 s interval) piles up frames, so counting files let a
        # morning of bursts cover for an afternoon of nothing (RL-56).
        missed = min(expected, sum(g["missed"] for g in gaps))
        # Never more than the frames that exist: a night camera has no schedule
        # bounds, so a day with no frames at all shows no gap to subtract.
        on_schedule = max(0, min(expected - missed, captured))
        missed = expected - on_schedule
    elif video.exists():
        # Frames already pruned. The built video is the next best witness,
        # but it undercounts whenever event-burst frames were left out of
        # it, so it is reported as a weaker source rather than as fact.
        captured = probe_frame_count(video)
        source = "video" if captured is not None else "unknown"
        if captured is not None:
            on_schedule = min(captured, expected)   # no gaps to read
            missed = max(0, expected - captured)
    else:
        captured = None
        source = "unknown"

    cam_misses = [m for m in misses if m.get("camera") == name]
    reasons = {}
    for miss in cam_misses:
        reason = miss.get("reason") or "error"
        reasons[reason] = reasons.get(reason, 0) + 1

    pct = None
    if on_schedule is not None and expected > 0:
        pct = round(100.0 * on_schedule / expected, 1)

    return {
        "camera": name,
        "interval_seconds": interval,
        "expected": expected,
        "captured": captured,
        "on_schedule": on_schedule,
        "missed": missed,
        "availability_pct": pct,
        "source": source,
        "gaps": gaps,
        "longest_gap_seconds": max((g["end"] - g["start"] for g in gaps), default=0),
        "hourly_missed": hours,
        "reasons": reasons,
    }


def day_report(cfg, date, tz=None, now=None):
    """Availability for every camera on one local date."""
    misses = read_capture_misses(cfg, date)
    return {"date": date.isoformat(),
            "cameras": [camera_day_report(cfg, cam, date, tz, now, misses)
                        for cam in cfg.get("cameras") or []]}


# --- Closed-day cache (RL-24) -------------------------------------------------
# A day before today no longer changes, but rebuilding its report is not free:
# once the frames are pruned the only witness is the daily video, and counting
# its frames means a subprocess per camera per day (a 14-day report took 5-6 s
# on a three-camera host). So past days are cached on disk next to
# build_status.json. Today is always computed live.
CACHE_NAME = "availability_cache.json"
# Bumped when the formula behind a cached report changes: older entries carry no
# (or a lower) version in their fingerprint, so they miss and are recomputed once.
CACHE_SCHEMA = 2
CACHE_KEEP_DAYS = 70          # past the longest report (60 days) plus a margin


def cache_path(cfg):
    return cfg["storage"]["root"] / CACHE_NAME


def _stat_part(path):
    try:
        st = path.stat()
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]


def fingerprint(cfg, cam, date):
    """What a closed day's report was computed from: the snapshot folder and
    the daily video as they are on disk, and the schedule they are judged
    against (interval, capture window, camera overrides, location). Any change to those
    is a cache miss; nothing else can change the answer."""
    day_dir = snapshots_dir(cfg) / cam["name"] / date.isoformat()
    video = videos_dir(cfg) / cam["name"] / "daily" / (date.isoformat() + ".mp4")
    ev = cfg.get("events") or {}
    place = {k: ev.get(k) for k in ("zip", "zip_code", "latitude", "longitude")}
    schedule = json.dumps(
        [camera_interval_seconds(cfg, cam), cfg.get("capture"),
         camera_daylight_config(cfg, cam), place], sort_keys=True, default=str)
    # A pause that started or ended after the day closed changes its answer.
    # Spans are clipped to a day either side so a pause still running does not
    # change a long-closed day's fingerprint every second.
    noon = int(dt.datetime.combine(date, dt.time(12)).replace(tzinfo=dt.timezone.utc).timestamp())
    lo, hi = noon - 2 * 86400, noon + 2 * 86400
    pauses = [[max(a, lo), min(b, hi)] for a, b in control.pause_epoch_spans(cfg, cam["name"])
              if b > lo and a < hi]
    return {"v": CACHE_SCHEMA, "dir": _stat_part(day_dir), "video": _stat_part(video),
            "schedule": hashlib.sha256(schedule.encode("utf-8")).hexdigest()[:12],
            "paused": hashlib.sha256(json.dumps(pauses).encode("utf-8")).hexdigest()[:12]}


def _read_cache(cfg):
    """The cache as a dict, {} when absent. An unreadable or corrupt file is a
    miss, logged and then overwritten by the next write; it is never an error."""
    path = cache_path(cfg)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return data["entries"]
        raise ValueError("unexpected layout")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("availability cache %s is unreadable (%s); recomputing", path, exc)
        return {}


def _write_cache(cfg, fresh, today):
    """Merge `fresh` into what is on disk (another worker may have added to it
    since this one read it) and replace the file atomically."""
    path = cache_path(cfg)
    keep_from = (today - dt.timedelta(days=CACHE_KEEP_DAYS)).isoformat()
    entries = _read_cache(cfg)
    entries.update(fresh)
    entries = {k: v for k, v in entries.items() if k.split("|", 1)[0] >= keep_from}
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"entries": entries}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("could not write the availability cache %s: %s", path, exc)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def latest_frames(cfg, now=None, tz=None):
    """Per camera: the newest frame's name and age, and whether the camera is
    inside its capture window right now. Lets the page say Online / Offline
    without guessing whether a quiet camera is supposed to be capturing."""
    import capture
    from common import local_now
    # The capture loop's clock: local time in the capture timezone (which can
    # differ from the host's, e.g. a UTC container), so "in its window" here
    # means what it means to capture.
    now = now or local_now(tz)
    out = {}
    try:
        save_errors = read_capture_status(cfg)
    except Exception:
        log.exception("capture status unreadable")
        save_errors = {}
    for cam in cfg.get("cameras") or []:
        name = cam["name"]
        found = newest_frame(cfg, name)
        age = frame = None
        if found is not None:
            try:
                age = max(0, int(now.timestamp() - found.stat().st_mtime))
                frame = f"{found.parent.name}/{found.name}"
            except OSError:
                pass
        try:
            in_window = bool(capture.within_window(
                now, cfg["capture"], capture.DaylightWindow(cfg, tz, cam)))
        except Exception:
            log.exception("%s: capture window check failed", name)
            in_window = True            # fail open, as capture itself does
        out[name] = {"frame": frame, "age_seconds": age, "in_window": in_window,
                     "interval_seconds": camera_interval_seconds(cfg, cam)}
        if name in save_errors:
            out[name]["save_error"] = save_errors[name]
    return out


def report(cfg, days=14, tz=None, today=None):
    """Rolling availability, newest day first. Days before today come from the
    closed-day cache when the folder and video they were computed from are
    unchanged; today is always computed from the frames."""
    from common import local_today
    today = today or local_today(tz)
    now = dt.datetime.now()
    cached = _read_cache(cfg)
    fresh = {}
    out = []
    for back in range(days):
        date = today - dt.timedelta(days=back)
        if date >= today:
            out.append(day_report(cfg, date, tz, now if date == today else None))
            continue
        misses = None
        cams = []
        for cam in cfg.get("cameras") or []:
            key = f"{date.isoformat()}|{cam['name']}"
            fp = fingerprint(cfg, cam, date)
            hit = cached.get(key)
            if hit and hit.get("fp") == fp:
                cams.append(hit["report"])
                continue
            if misses is None:
                misses = read_capture_misses(cfg, date)
            entry = camera_day_report(cfg, cam, date, tz, None, misses)
            cams.append(entry)
            # A day with neither frames nor a video has nothing worth keeping,
            # and no witness to notice it changing.
            if fp["dir"] is not None or fp["video"] is not None:
                fresh[key] = {"fp": fp, "report": entry}
        out.append({"date": date.isoformat(), "cameras": cams})
    if fresh:
        _write_cache(cfg, fresh, today)
    return {"days": out, "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "latest": latest_frames(cfg, tz=tz)}
