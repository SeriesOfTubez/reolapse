"""Compute per-camera and system-wide storage usage and growth-rate estimates.

Runs automatically after each nightly daily build (see build_timelapse.py)
and writes data/storage_stats.json, which the web UI's Storage tab reads.
Can also be run standalone: `python storage_stats.py [--config PATH]`.

Everything here is a plain disk scan — no assumptions about image content,
so it works the same whether a camera is 2MP or 12MP.
"""

import argparse
import datetime as dt
import json
import shutil

from common import load_config, snapshots_dir, videos_dir, yearly_frames_dir

GB = 1024 ** 3


def _dir_bytes_and_count(path, pattern="*"):
    if not path.is_dir():
        return 0, 0
    total = count = 0
    for f in path.rglob(pattern):
        if f.is_file():
            total += f.stat().st_size
            count += 1
    return total, count


def _frames_per_day(capture_cfg):
    """How many snapshots/day a camera produces, honoring a start/end window."""
    interval = capture_cfg.get("interval_seconds", 60)
    start, end = capture_cfg.get("start_time"), capture_cfg.get("end_time")
    if start and end:
        sh, sm = (int(x) for x in start.split(":"))
        eh, em = (int(x) for x in end.split(":"))
        window_seconds = max(0, (eh * 3600 + em * 60) - (sh * 3600 + sm * 60))
    else:
        window_seconds = 86400
    return window_seconds / interval if interval else 0


def _leading_date(name):
    """The YYYY-MM-DD a daily video, event clip or snapshot folder name starts with."""
    try:
        return dt.date.fromisoformat(name[:10])
    except ValueError:
        return None


def _earliest_recorded_day(cfg):
    """The first day ReoLapse has anything on record for, or None.

    Snapshot folders alone cannot answer this: they are pruned after
    keep_snapshots_days, so measuring from them makes every install look a few
    days old, and anything amortised over that span (event clips) looks ~10x
    faster-growing than it is. The yearly archive frames are permanent, so they
    usually hold the true first day; daily videos, event clips and snapshot
    folders cover installs that archive nothing."""
    dates = []
    snap_root = snapshots_dir(cfg)
    if snap_root.is_dir():
        for cam_dir in snap_root.iterdir():
            if cam_dir.is_dir():
                dates += [_leading_date(d.name) for d in cam_dir.iterdir() if d.is_dir()]
    vid_root = videos_dir(cfg)
    if vid_root.is_dir():
        for kind in ("daily", "events"):
            dates += [_leading_date(f.name) for f in vid_root.glob(f"*/{kind}/*.mp4")]
    yearly_root = yearly_frames_dir(cfg)
    if yearly_root.is_dir():
        # <camera>/<year>/MM-DD_HHMMSS.jpg
        for year_dir in yearly_root.glob("*/*"):
            if not (year_dir.is_dir() and year_dir.name.isdigit()):
                continue
            for f in year_dir.glob("*.jpg"):
                dates.append(_leading_date(f"{year_dir.name}-{f.name[:5]}"))
    dates = [d for d in dates if d is not None]
    return min(dates) if dates else None


def _history_days(cfg, today=None):
    """Days ReoLapse has been recording (at least 1). Used to turn the event
    clips on disk into a daily rate."""
    earliest = _earliest_recorded_day(cfg)
    today = today or dt.date.today()
    if earliest is None:
        return 1
    return max(1, (today - earliest).days + 1)


def _measured_snapshot_bytes_per_day(cam_snap_dir, today=None):
    """Mean size of this camera's COMPLETE snapshot days (every day folder but
    today's, which is still filling), or None when there is none yet.

    Measured rather than derived from interval_seconds because burst capture
    (storms, wind, snow) takes a frame every burst_interval_seconds, so a busy
    day holds several times the frames the interval alone predicts."""
    if not cam_snap_dir.is_dir():
        return None
    today = today or dt.date.today()
    sizes = []
    for day_dir in cam_snap_dir.iterdir():
        day = _leading_date(day_dir.name) if day_dir.is_dir() else None
        if day is None or day >= today:
            continue
        sizes.append(_dir_bytes_and_count(day_dir, "*.jpg")[0])
    return sum(sizes) / len(sizes) if sizes else None


HEAVY_DAY_WINDOW = 14     # complete days looked at for the heaviest one


def live_disk(cfg):
    """The disk numbers as they are right now (a statvfs call, cheap). The one
    implementation: compute_stats stores them, /api/storage and the MQTT
    publisher overlay them on a stats file that may be days old."""
    total, free, used_pct = _disk_usage(cfg["storage"]["root"])
    return {"disk_total_gb": round(total / GB, 1), "disk_free_gb": round(free / GB, 1),
            "disk_used_pct": used_pct,
            "disk_checked_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


def _heavy_day(cfg, today=None):
    """The heaviest of the last HEAVY_DAY_WINDOW complete days, as
    {"date", "gb"}, or None. A day's growth is what it added: every camera's
    snapshot folder for it (only while that folder is still on disk), the daily
    video named for it, and the event clips whose file name starts with it. A
    day with no snapshot folder on disk is skipped: its frames are pruned, so
    its size would read as nearly nothing and say nothing about a heavy day."""
    today = today or dt.date.today()
    snap_root, vid_root = snapshots_dir(cfg), videos_dir(cfg)
    best = None
    for back in range(1, HEAVY_DAY_WINDOW + 1):
        day = today - dt.timedelta(days=back)
        iso = day.isoformat()
        total, have_snapshots = 0, False
        for cam in cfg["cameras"]:
            folder = snap_root / cam["name"] / iso
            if folder.is_dir():
                have_snapshots = True
                total += _dir_bytes_and_count(folder, "*.jpg")[0]
            video = vid_root / cam["name"] / "daily" / f"{iso}.mp4"
            if video.is_file():
                total += video.stat().st_size
            events = vid_root / cam["name"] / "events"
            if events.is_dir():
                total += sum(f.stat().st_size for f in events.glob(f"{iso}*.mp4") if f.is_file())
        if have_snapshots and (best is None or total > best[1]):
            best = (iso, total)
    return {"date": best[0], "gb": round(best[1] / GB, 2)} if best else None


def compute_stats(cfg) -> dict:
    root = cfg["storage"]["root"]
    capture_cfg = cfg["capture"]
    frames_per_day = _frames_per_day(capture_cfg)
    archive_frames_per_day = cfg.get("yearly", {}).get("archive_frames_per_day", 24)

    cameras = {}
    sys_snap_bytes = sys_snap_per_day = 0
    sys_daily_bytes = sys_daily_per_day = 0
    sys_yearly_frame_bytes = sys_yearly_per_day = 0
    sys_yearly_video_bytes = 0
    sys_events_bytes = 0

    for cam in cfg["cameras"]:
        name = cam["name"]

        snap_bytes, snap_count = _dir_bytes_and_count(snapshots_dir(cfg) / name, "*.jpg")
        avg_frame_bytes = (snap_bytes / snap_count) if snap_count else 0
        measured = _measured_snapshot_bytes_per_day(snapshots_dir(cfg) / name)
        snap_per_day = measured if measured is not None else avg_frame_bytes * frames_per_day

        daily_bytes, daily_count = _dir_bytes_and_count(
            videos_dir(cfg) / name / "daily", "*.mp4")
        daily_avg = (daily_bytes / daily_count) if daily_count else 0

        yearly_frame_bytes, _ = _dir_bytes_and_count(yearly_frames_dir(cfg) / name, "*.jpg")
        yearly_per_day = avg_frame_bytes * archive_frames_per_day

        yearly_video_bytes, yearly_video_count = _dir_bytes_and_count(
            videos_dir(cfg) / name / "yearly", "*.mp4")
        yearly_video_avg = (yearly_video_bytes / yearly_video_count) if yearly_video_count else 0

        events_bytes, events_count = _dir_bytes_and_count(
            videos_dir(cfg) / name / "events", "*.mp4")

        cameras[name] = {
            "avg_snapshot_kb": round(avg_frame_bytes / 1024, 1),
            "snapshots_gb": round(snap_bytes / GB, 2),
            "snapshots_gb_per_day": round(snap_per_day / GB, 3),
            "daily_video_gb_total": round(daily_bytes / GB, 2),
            "daily_video_count": daily_count,
            "daily_video_avg_mb": round(daily_avg / 1024 / 1024, 1),
            "yearly_frames_gb": round(yearly_frame_bytes / GB, 3),
            "yearly_gb_per_day": round(yearly_per_day / GB, 4),
            "yearly_video_gb_total": round(yearly_video_bytes / GB, 3),
            "yearly_video_count": yearly_video_count,
            "yearly_video_avg_mb": round(yearly_video_avg / 1024 / 1024, 1),
            "events_gb_total": round(events_bytes / GB, 2),
            "events_count": events_count,
        }

        sys_snap_bytes += snap_bytes
        sys_snap_per_day += snap_per_day
        sys_daily_bytes += daily_bytes
        sys_daily_per_day += daily_avg  # one daily video per camera per day
        sys_yearly_frame_bytes += yearly_frame_bytes
        sys_yearly_per_day += yearly_per_day
        sys_yearly_video_bytes += yearly_video_bytes
        sys_events_bytes += events_bytes

    system = {
        "snapshots_gb": round(sys_snap_bytes / GB, 2),
        "snapshots_gb_per_day": round(sys_snap_per_day / GB, 3),
        "daily_video_gb_total": round(sys_daily_bytes / GB, 2),
        "daily_video_gb_per_day": round(sys_daily_per_day / GB, 3),
        "yearly_frames_gb": round(sys_yearly_frame_bytes / GB, 3),
        "yearly_gb_per_day": round(sys_yearly_per_day / GB, 4),
        "yearly_video_gb_total": round(sys_yearly_video_bytes / GB, 3),
        "events_gb_total": round(sys_events_bytes / GB, 2),
        "grand_total_gb": round(
            (sys_snap_bytes + sys_daily_bytes + sys_yearly_frame_bytes
             + sys_yearly_video_bytes + sys_events_bytes) / GB, 2),
        "projected_daily_video_30d_gb": round(sys_daily_per_day * 30 / GB, 1),
        "projected_daily_video_365d_gb": round(sys_daily_per_day * 365 / GB, 1),
    }
    system.update(live_disk(cfg))

    system["retention"] = _retention_summary(cfg)
    system["build_time"] = _build_time_summary(cfg)
    history_days = _history_days(cfg)
    system["history_days"] = history_days      # lets /api/storage redo the forecast with live free space
    system["forecast"] = _forecast(cfg, system, history_days)
    system["heavy_day"] = _heavy_day(cfg)

    return {
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cameras": cameras,
        "system": system,
    }


def _retention_summary(cfg):
    """0 means "forever" throughout — surfaced as-is; the UI/README explain it."""
    return {
        "snapshot_days": cfg["storage"].get("keep_snapshots_days", 0),
        "daily_video_days": cfg["daily_video"].get("retention_days", 0),
        "yearly_video_years": cfg.get("yearly", {}).get("retention_years", 0),
        "events_video_days": cfg.get("events_video", {}).get("retention_days", 0),
    }


def _build_time_summary(cfg, sample_limit=60):
    path = cfg["storage"]["root"] / "build_times.jsonl"
    if not path.exists():
        return {"avg_seconds": None, "avg_minutes": None, "last_seconds": None, "samples": 0}
    entries = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()
               if ln.strip()][-sample_limit:]
    if not entries:
        return {"avg_seconds": None, "avg_minutes": None, "last_seconds": None, "samples": 0}
    seconds = [e["seconds"] for e in entries]
    avg = sum(seconds) / len(seconds)
    return {
        "avg_seconds": round(avg, 1),
        "avg_minutes": round(avg / 60, 1),
        "last_seconds": seconds[-1],
        "samples": len(seconds),
    }


def _human_duration(days: float) -> str:
    def unit(n, word):
        return f"~1 {word}" if n == 1 else f"~{n} {word}s"
    if days < 1:
        return unit(round(days * 24), "hour")
    if days < 60:
        return unit(round(days), "day")
    if days < 730:
        return unit(round(days / 30), "month")
    years = days / 365
    # One decimal is useful at 2-10 years; beyond that the tenth is noise, and
    # "~1558.1 years" just reads as a bug.
    if years < 10:
        return unit(round(years, 1), "year")
    return f"~{round(years):,} years"


def _days_until_full(free_gb, tiers, unbounded_gb_per_day):
    """Days until `free_gb` is used up, or None if it never is.

    `tiers` is [(rate_gb_per_day, growth_left_gb)]: each grows at its rate until
    it has added growth_left (its retention ceiling), then stops; the unbounded
    rate never stops. Walks the moments the tiers top out, so a tier that fills
    in a week does not count as growing for a year."""
    if free_gb <= 0:
        return 0.0
    growing = sorted(((left / rate, rate) for rate, left in tiers if rate > 0 and left > 0))
    rate_now = unbounded_gb_per_day + sum(rate for _t, rate in growing)
    t = used = 0.0
    for tops_out_at, rate in growing:
        step = rate_now * (tops_out_at - t)
        if used + step >= free_gb:
            return t + (free_gb - used) / rate_now
        used += step
        t = tops_out_at
        rate_now -= rate
    if unbounded_gb_per_day > 0:
        return t + (free_gb - used) / unbounded_gb_per_day
    return None


def _forecast(cfg, system, history_days):
    """Where storage is headed: a steady-state ceiling for tiers with finite
    retention, plus a runway estimate for whatever still grows forever (the
    yearly archive frames always do — that's a deliberate, non-negotiable
    design choice, since they're the only way to ever regenerate a pruned
    yearly video).

    `history_days` is how long ReoLapse has been recording (_history_days).
    Event clips arrive irregularly, so their rate is the clips on disk over the
    span they were collected in: the history, or the events retention when that
    is shorter (older clips have been pruned).
    """
    retention = _retention_summary(cfg)
    events_span = history_days
    if retention["events_video_days"]:
        events_span = min(events_span, retention["events_video_days"])
    events_gb_per_day = system["events_gb_total"] / max(1, events_span)

    ceiling_gb = 0.0     # eventual size of every finite-retention tier
    current_gb = 0.0     # what those same tiers occupy right now
    unbounded_gb_per_day = 0.0  # tiers with no cap — grows forever
    tiers = []           # (rate, growth left) of each finite-retention tier

    def bound(days_or_years, rate_per_day, current):
        nonlocal ceiling_gb, current_gb, unbounded_gb_per_day
        if days_or_years:
            ceiling = rate_per_day * days_or_years
            ceiling_gb += ceiling
            current_gb += current
            tiers.append((rate_per_day, max(0.0, ceiling - current)))
        else:
            unbounded_gb_per_day += rate_per_day

    # Snapshots: pruning keeps every day newer than today - keep_snapshots_days,
    # i.e. that many full days plus today's folder.
    snapshot_days = retention["snapshot_days"]
    bound(snapshot_days + 1 if snapshot_days else 0,
          system["snapshots_gb_per_day"], system["snapshots_gb"])
    bound(retention["daily_video_days"], system["daily_video_gb_per_day"], system["daily_video_gb_total"])
    bound(retention["events_video_days"], events_gb_per_day, system["events_gb_total"])
    # Yearly archive frames: always unbounded, no config can cap this.
    unbounded_gb_per_day += system["yearly_gb_per_day"]
    # Yearly rendered videos: tiny (one file/camera/year) and capped separately
    # in years, not days — fold its (small) eventual size in directly.
    if retention["yearly_video_years"]:
        ceiling_gb += system["yearly_video_gb_total"]  # already near steady state or shrinking
        current_gb += system["yearly_video_gb_total"]
    else:
        # Grows by ~one small file/camera/year — negligible, not worth its
        # own rate term, but it IS unbounded, so note it qualitatively only.
        pass

    growth_needed_gb = max(0.0, ceiling_gb - current_gb)
    remaining_free_gb = system["disk_free_gb"] - growth_needed_gb

    result = {
        "bounded_ceiling_gb": round(ceiling_gb, 1),
        "bounded_current_gb": round(current_gb, 1),
        "growth_needed_gb": round(growth_needed_gb, 1),
        "unbounded_gb_per_day": round(unbounded_gb_per_day, 3),
        "unbounded_gb_per_year": round(unbounded_gb_per_day * 365, 1),
    }

    if remaining_free_gb <= 0:
        # The retention settings need more than the disk has. That is a
        # configuration problem, not necessarily an emergency: runway_days is
        # how long until the disk is actually full at today's rates (0 only
        # when it already is), so the header banner and Home Assistant do not
        # read "short at steady state" as "full tomorrow".
        days = _days_until_full(system["disk_free_gb"], tiers, unbounded_gb_per_day)
        result["verdict"] = "shortage"
        result["shortage_gb"] = round(-remaining_free_gb, 1)
        result["runway_days"] = round(days, 1) if days is not None else 0
        result["runway_label"] = ("the disk is full" if not days
                                  else f"disk full in {_human_duration(days)}")
        return result

    if unbounded_gb_per_day <= 0:
        result["verdict"] = "excess"
        result["excess_gb"] = round(remaining_free_gb, 1)
        result["runway_days"] = None
        result["runway_label"] = "storage stabilizes once retention limits are reached"
        return result

    runway_days = remaining_free_gb / unbounded_gb_per_day
    result["verdict"] = "runway"
    result["runway_days"] = round(runway_days, 1)
    result["runway_label"] = _human_duration(runway_days)
    return result


def _disk_usage(path):
    path = path if path.exists() else path.parent
    usage = shutil.disk_usage(path)
    # Percent of *usable* space, the way df computes Use%: used / (used + free).
    # Deliberately not used / total: where a filesystem sets a root reserve
    # (ext4 defaults to 5%, though cloud images often ship with 0) those blocks
    # count as neither used nor free, so an unprivileged writer -- capture.py,
    # for one -- can be out of space while used/total still reads ~95%. Matching
    # df keeps this gauge honest wherever a reserve is set.
    #
    # Note the percentage alone is a poor alarm regardless: this host broke at a
    # reported 98% with 2.0 GB free, which was ~1.4 days of runway against
    # ~1.2 GB/day of growth. Space warnings should lean on the runway forecast
    # below, not just on this number.
    usable = usage.used + usage.free
    used_pct = round(100 * usage.used / usable) if usable else 0
    return usage.total, usage.free, used_pct


def write_stats(cfg, out_path=None):
    stats = compute_stats(cfg)
    out_path = out_path or (cfg["storage"]["root"] / "storage_stats.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(stats, f, indent=2)
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None)
    args = parser.parse_args()
    stats = write_stats(load_config(args.config))
    print(json.dumps(stats, indent=2))
