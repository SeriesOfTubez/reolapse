#!/usr/bin/env python3
"""Build timelapse videos from captured snapshots.

Daily video for yesterday (also archives each day's yearly frame):
    python build_timelapse.py daily

Specific date / camera:
    python build_timelapse.py daily --date 2026-07-04 --camera front-yard

Yearly video (rebuild any time; uses frames archived by the daily build):
    python build_timelapse.py yearly --year 2026

Thumbnails (poster + hover sprite) for videos built before they existed; the
nightly daily build does this by itself, this is the manual form:
    python build_timelapse.py thumbs

Only one build runs at a time (a lock file in the storage root). A second one
exits 75 unless given --wait, which waits for the running build.
"""

import argparse
import contextlib
import datetime as dt
import errno
import getpass
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: no advisory locks, builds are not serialised
    fcntl = None

import events
from common import (NO_VIDEO_MARKERS, YEARLY_ARCHIVED_MARKER, build_lock_wait_minutes, build_status_path,
                    camera_events_enabled, daily_retry_attempts, daily_retry_per_night,
                    read_daily_retries, write_daily_retries,
                    camera_include_events_in_daily, camera_interval_seconds,
                    event_gap_minutes, event_min_frames, load_config,
                    local_today, mp4_duration_seconds, probe_frame_count, read_build_status,
                    record_build_history, remove_video_files, sidecar_path, snapshots_dir,
                    sprite_detail as sprite_detail_setting, sweep_orphan_sidecars,
                    clear_sprite_redo_request, read_sprite_redo_request,
                    tzinfo_for, videos_dir, yearly_frames_dir)

log = logging.getLogger("timelapse")

MIN_FRAMES = 2

BUILD_LOCKED_EXIT = 75      # EX_TEMPFAIL: "try again later"
BUILD_LOCK_NAME = "build.lock"
BUILD_LOCK_POLL_SECONDS = 5.0


class BuildLocked(Exception):
    """Another build holds the build lock (and --wait, if any, ran out)."""

    def __init__(self, holder=None):
        self.holder = holder
        super().__init__(holder_text(holder))


def holder_text(holder):
    """` (pid 1234: daily --date 2026-12-05)` or '' when nothing is known."""
    if not isinstance(holder, dict) or "pid" not in holder:
        return ""
    command = holder.get("command")
    return f" (pid {holder['pid']}: {command})" if command else f" (pid {holder['pid']})"


def describe_command(args):
    """The command line as shown in the lock file and the refusal message."""
    parts = [args.command]
    if getattr(args, "redo", False):
        parts.append("--redo")
    for flag, attr in (("--date", "date"), ("--year", "year"), ("--camera", "camera")):
        value = getattr(args, attr, None)
        if value is not None:
            parts += [flag, str(value)]
    return " ".join(parts)


def build_lock_path(cfg):
    return Path(cfg["storage"]["root"]) / BUILD_LOCK_NAME


def _read_holder(fd):
    """Best-effort: whoever holds the lock wrote a JSON line into the file."""
    try:
        holder = json.loads(os.pread(fd, 4096, 0).decode("utf-8"))
    except (OSError, ValueError):
        return None
    return holder if isinstance(holder, dict) else None


@contextlib.contextmanager
def build_lock(cfg, command, wait_seconds=None, poll_seconds=BUILD_LOCK_POLL_SECONDS):
    """Hold <storage.root>/build.lock for the duration: one build at a time,
    across processes and across containers sharing the storage volume.

    flock, so the kernel drops it when the process dies (no stale locks). The
    file is never deleted (deleting lock files reintroduces the race) and never
    truncated before the lock is held (that would erase the holder's details).
    The fd is non-inheritable, so an ffmpeg that outlives a killed build does
    not keep the lock. wait_seconds=None refuses at once; otherwise polls every
    poll_seconds. Raises BuildLocked on refusal.

    Open failure -> logged, SystemExit(1) (a root the build can't write would
    fail the build anyway). flock unsupported on the filesystem -> one WARNING,
    the build proceeds unprotected (that is how builds behaved before the lock).
    """
    if fcntl is None:
        log.debug("no fcntl on this platform; builds are not serialised")
        yield
        return
    path = build_lock_path(cfg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # No O_TRUNC; os.open's fd is non-inheritable (PEP 446). Keep it so.
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        try:
            user = getpass.getuser()
        except Exception:
            user = "unknown"
        log.error("cannot open the build lock %s as user %s: %s", path, user, exc)
        sys.exit(1)
    try:
        protected = _acquire(fd, path, wait_seconds, poll_seconds)
        if protected:
            try:
                os.ftruncate(fd, 0)
                os.pwrite(fd, (json.dumps({
                    "pid": os.getpid(), "command": command,
                    "started_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }) + "\n").encode("utf-8"), 0)
            except OSError:
                log.debug("could not write build lock details", exc_info=True)
        yield
    finally:
        os.close(fd)        # releases the flock


def _acquire(fd, path, wait_seconds, poll_seconds):
    """Take the flock. True = held, False = unsupported here (fail open)."""
    deadline = None if wait_seconds is None else time.monotonic() + wait_seconds
    announced = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                name = errno.errorcode.get(exc.errno, str(exc.errno))
                log.warning("build lock unsupported on %s (%s): builds are not "
                            "protected from running at the same time", path, name)
                return False
        holder = _read_holder(fd)
        if deadline is None or time.monotonic() >= deadline:
            raise BuildLocked(holder)
        if not announced:
            announced = True
            log.info("waiting for the running build%s to finish, up to %g min",
                     holder_text(holder), wait_seconds / 60)
        time.sleep(max(0.0, min(poll_seconds, deadline - time.monotonic())))


@contextlib.contextmanager
def build_status(cfg, kind, label, history=True):
    """Mark a build running in data/build_status.json for the duration, then
    idle, so the web UI can show a "building…" indicator. Best-effort — a
    status-write failure never affects the build itself.

    Yields a heartbeat callable; call it as work completes so a build that runs
    for hours is not mistaken for one that died.

    `history=False` is for work that is not a video build (the hover-preview
    redo): it writes no build-history line (so it can never become a gallery
    "Build failed" card), and when it succeeds it hands back the previous
    `last` record, so it does not hide the failure of the daily build that ran
    just before it."""
    path = build_status_path(cfg)
    started = time.time()
    previous_last = None
    if not history:
        try:
            previous_last = json.loads(path.read_text(encoding="utf-8")).get("last")
        except (OSError, ValueError, AttributeError):
            previous_last = None

    def _write(payload):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            log.debug("could not write build status", exc_info=True)

    def heartbeat(detail=None):
        """Refresh the running marker. Called as each camera finishes so a long
        build keeps proving it is alive -- see read_build_status, which times a
        build out against this, not against when it started."""
        _write({"state": "running", "kind": kind, "label": str(label),
                "started_epoch": started,
                "heartbeat_epoch": time.time(),
                "detail": detail,
                # When the build STARTED (MQTT publishes it): from `started`,
                # not the clock at this heartbeat.
                "started_at": dt.datetime.fromtimestamp(started).strftime("%Y-%m-%d %H:%M:%S")})

    # The caller fills these in as it learns them: which cameras the build
    # covers, and which of them failed. They only feed the history line.
    heartbeat.cameras = []
    heartbeat.failed = []
    heartbeat()
    ok = True
    try:
        yield heartbeat
    except BaseException:
        ok = False
        raise
    finally:
        seconds = round(time.time() - started, 1)
        if not history and ok and isinstance(previous_last, dict):
            _write({"state": "idle", "last": previous_last})
        else:
            _write({"state": "idle", "last": {
                "kind": kind, "label": str(label), "ok": ok,
                "seconds": seconds,
                "finished_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}})
        if history:
            record_history(cfg, kind, label, heartbeat.cameras, ok, seconds,
                           None if ok else ("cameras_failed" if heartbeat.failed else "interrupted"))


def record_history(cfg, kind, label, cameras, ok, seconds, reason_key=None, retry=False):
    """Append to the build history (RL-24). Best-effort, like the status file: a
    history write must never turn a finished build into a failed one. Only a
    fixed reason phrase is stored (common.BUILD_REASONS); the cause is logged."""
    try:
        record_build_history(cfg, kind, label, cameras, ok, seconds, reason_key, retry=retry)
    except Exception:
        log.exception("could not record the build history")


WORKDIR_PREFIX = "timelapse_"           # build_video's TemporaryDirectory prefix
DEFAULT_STALE_BUILD_HOURS = 24


def cleanup_stale_build_files(cfg, now=None):
    """Delete leftovers from builds that were killed mid-run.

    build_video encodes in a `timelapse_*` TemporaryDirectory next to the output
    and writes the video as `<name>.mp4.part`; the yearly archive copies frames
    via `<name>.jpg.part`. All of those clean up on a normal exit, but a build
    killed outright (OOM, reboot, `systemctl stop`, a full disk) leaves them
    behind for good. Two working folders from August once held 4.5 GB.

    Two guards, both required before anything is deleted:
      * no build is running right now (read_build_status, which already treats
        a long-silent heartbeat as dead), and
      * the leftover is older than storage.stale_build_cleanup_hours
        (default 24; 0 turns the cleanup off).
    Runs at the start of every build, before this build marks itself running,
    so a build never sees its own files. Best-effort: a failure here is logged
    and never stops the build. Returns (items_removed, bytes_removed).
    """
    try:
        hours = float((cfg.get("storage") or {}).get(
            "stale_build_cleanup_hours", DEFAULT_STALE_BUILD_HOURS))
    except (TypeError, ValueError):
        hours = DEFAULT_STALE_BUILD_HOURS
    if hours <= 0:
        return 0, 0
    if read_build_status(cfg).get("state") == "running":
        log.info("another build is running; skipping stale build-file cleanup")
        return 0, 0
    cutoff = (now or time.time()) - hours * 3600

    def old(p):
        try:
            return p.lstat().st_mtime < cutoff
        except OSError:
            return False

    def size_of(p):
        if p.is_symlink() or not p.is_dir():
            return p.lstat().st_size
        return sum(f.lstat().st_size for f in p.rglob("*") if not f.is_symlink() and f.is_file())

    candidates = []
    vroot = videos_dir(cfg)
    if vroot.is_dir():
        for type_dir in vroot.glob("*/*"):
            if not type_dir.is_dir() or type_dir.is_symlink():
                continue
            for p in type_dir.iterdir():
                if p.name.startswith(WORKDIR_PREFIX) and p.is_dir() and not p.is_symlink():
                    candidates.append(p)
                elif p.name.endswith((".mp4.part", ".jpg.part")) and p.is_file():
                    candidates.append(p)
    yroot = yearly_frames_dir(cfg)
    if yroot.is_dir():
        candidates += [p for p in yroot.glob("*/*/*.jpg.part") if p.is_file()]

    removed = freed = 0
    for p in candidates:
        if not old(p):
            continue
        try:
            nbytes = size_of(p)
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            else:
                p.unlink()
        except OSError as exc:
            log.warning("could not remove stale build leftover %s: %s", p, exc)
            continue
        removed += 1
        freed += nbytes
        log.info("removed stale build leftover %s (%.1f MB)", p, nbytes / 1e6)
    if removed:
        log.info("stale build cleanup: removed %d item(s), freed %.1f GB", removed, freed / 1e9)
    return removed, freed


def require_ffmpeg():
    if not shutil.which("ffmpeg"):
        sys.exit(
            "ffmpeg not found on PATH. Install it first:\n"
            "  Windows:  winget install Gyan.FFmpeg\n"
            "  Debian:   sudo apt install ffmpeg"
        )


def run_ffmpeg(cmd, total=None, progress=None, interval=5.0):
    """Run ffmpeg, optionally reporting encoded-frame counts as it goes.

    `-progress pipe:1` makes ffmpeg emit machine-readable key=value blocks on
    stdout, and `-nostats` suppresses the human-readable status line that would
    otherwise interleave with them. stderr stays attached to ours, so warnings
    and errors reach the log exactly as they did before.

    Reports are throttled to `interval` seconds: ffmpeg emits a block per
    frame, and the callback's job is to rewrite a status file on disk.
    """
    if progress is None:
        subprocess.run(cmd, check=True)
        return
    cmd = cmd[:1] + ["-nostats", "-progress", "pipe:1"] + cmd[1:]
    last = 0.0
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    try:
        for line in proc.stdout:
            key, _, value = line.strip().partition("=")
            if key != "frame":
                continue
            now = time.monotonic()
            if now - last < interval:
                continue
            last = now
            try:
                progress(int(value), total)
            except Exception:
                log.debug("progress callback failed", exc_info=True)
    finally:
        proc.stdout.close()
        rc = proc.wait()
    if rc != 0:
        raise subprocess.CalledProcessError(rc, cmd)


# --- Sidecars: poster, hover sprite, frame clock (RL-19) ----------------------
POSTER_WIDTH = 640
SPRITE_FRAMES = 12
SPRITE_FRAME_WIDTH = 240
SIDECAR_TIMEOUT_SECONDS = 300
FRAMES_FILE_VERSION = 1


def _ffmpeg_image(cmd, dest: Path):
    """Run an ffmpeg that writes one JPEG, via `<dest>.part` and a rename so a
    reader never sees half a file. The command is an argument list (never a
    shell) and the output path is always derived from the validated video path
    by the callers. Returns True when a non-empty file ended up at `dest`."""
    part = dest.with_name(dest.name + ".part")
    try:
        subprocess.run(cmd + ["-f", "image2", "-update", "1", str(part)], check=True,
                       stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=SIDECAR_TIMEOUT_SECONDS)
        if not part.is_file() or part.stat().st_size == 0:
            return False
        os.replace(part, dest)
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        log.warning("thumbnail for %s failed: %s", dest.name,
                    (getattr(exc, "stderr", None) or b"").decode("utf-8", "replace").strip()[-300:] or exc)
        return False
    finally:
        with contextlib.suppress(OSError):
            part.unlink()


# A sprite is read keyframes-only when the video has at least this many
# keyframes, so at least half of its 12 tiles show different moments.
SPRITE_MIN_KEYFRAMES = SPRITE_FRAMES // 2


def keyframe_count(video: Path):
    """Keyframes in the video, from the packet flags (no decoding: ~1 s for an
    896 MB daily on the 2-core VM). 0 when it can't be read."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                              "-show_entries", "packet=flags", "-of", "csv=p=0", str(video)],
                             check=True, stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=SIDECAR_TIMEOUT_SECONDS).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return 0
    return sum(1 for line in out.splitlines() if "K" in line)


def _thumb_image(video: Path, dest: Path, before_input, after_input, keyframes_only=True):
    """Make one sidecar image, reading keyframes only (`-skip_frame nokey`) when
    asked. Decoding every frame of a long timelapse is what costs: on the 2-core
    VM a 250 s / 896 MB daily took 119 s for its sprite, keyframes only 4 s.
    A clip with ONE keyframe (most event clips) gives keyframes-only nothing to
    show and ffmpeg still exits 0 without writing a file: then, and whenever
    keyframes-only is not asked for, the video is decoded in full (such clips
    are short, so that is cheap)."""
    base = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    tail = ["-i", str(video)] + after_input
    if keyframes_only and _ffmpeg_image(base + ["-skip_frame", "nokey"] + before_input + tail, dest):
        return True
    return _ffmpeg_image(base + before_input + tail, dest)


def make_poster(video: Path):
    """`<name>.jpg`: the first keyframe at or after half the video's length
    (the exact frame there when the video has no keyframe after it), 640 px wide."""
    duration = mp4_duration_seconds(video)
    at = max(0.0, duration * 0.5) if duration else 0.0
    return _thumb_image(video, sidecar_path(video, ".jpg"), ["-ss", f"{at:.3f}"],
                        ["-frames:v", "1", "-vf", f"scale={POSTER_WIDTH}:-2", "-q:v", "4"])


def make_sprite(video: Path, detail="fast"):
    """`<name>.sprite.jpg`: 12 frames evenly spaced over the video, 240 px wide
    each, in one row (`fps` picks the frame nearest each 1/12 of the way). Needs
    the length from the MP4 header; without it no sprite is made (the card
    simply has no hover scrub).

    `tpad` holds the last frame to the video's end: keyframes-only input stops
    at the last keyframe, and without it `fps` ran out early and the tile filter
    padded the last tiles with black (seen on a real 70 s daily). Videos with
    fewer than SPRITE_MIN_KEYFRAMES keyframes are decoded in full, since
    keyframes-only would repeat one or two moments across most tiles.

    detail="exact" (storage.sprite_detail) always decodes every frame: no
    keyframe probe and no `-skip_frame`. Anything else is the fast behaviour."""
    duration = mp4_duration_seconds(video)
    if not duration or duration <= 0:
        log.warning("no readable duration for %s, skipping its hover sprite", video.name)
        return False
    vf = (f"tpad=stop_mode=clone:stop_duration={duration:.3f},"
          f"fps={SPRITE_FRAMES / duration:.6f},scale={SPRITE_FRAME_WIDTH}:-2,"
          f"tile={SPRITE_FRAMES}x1")
    return _thumb_image(video, sidecar_path(video, ".sprite.jpg"), [],
                        ["-vf", vf, "-frames:v", "1", "-q:v", "5"],
                        keyframes_only=detail != "exact"
                        and keyframe_count(video) >= SPRITE_MIN_KEYFRAMES)


def frame_times(frames):
    """Seconds since local midnight for each frame, from its HHMMSS file name, in
    the order given. None when any name is not HHMMSS (nothing is guessed)."""
    out = []
    for f in frames:
        stem = Path(f).stem
        if len(stem) != 6 or not stem.isdigit():
            return None
        out.append(frame_seconds_of(stem))
    return out


def write_frames_file(video: Path, frames, frame_clock):
    times = frame_times(frames)
    if times is None:
        return False
    dest = sidecar_path(video, ".frames.json")
    part = dest.with_name(dest.name + ".part")
    try:
        part.write_text(json.dumps({"v": FRAMES_FILE_VERSION, "date": frame_clock["date"],
                                    "tz": frame_clock.get("tz"), "times": times},
                                   separators=(",", ":")), encoding="utf-8")
        os.replace(part, dest)
        return True
    except OSError:
        log.warning("could not write %s", dest.name, exc_info=True)
        with contextlib.suppress(OSError):
            part.unlink()
        return False


def finish_sidecars(video: Path, frames, frame_clock=None, sprite_detail="fast"):
    """After a (re)build: drop the previous sidecars so a stale poster never sits
    beside a new video, then make the new ones. Never raises."""
    try:
        for suffix in (".jpg", ".sprite.jpg", ".frames.json"):
            sidecar_path(video, suffix).unlink(missing_ok=True)
        make_poster(video)
        make_sprite(video, sprite_detail)
        if frame_clock:
            write_frames_file(video, frames, frame_clock)
    except Exception:
        log.exception("sidecar files for %s failed (the video itself is fine)", video.name)


def iter_videos(cfg, camera=None):
    root = videos_dir(cfg)
    if not root.is_dir():
        return
    for cam_dir in sorted(root.iterdir()):
        if not cam_dir.is_dir() or (camera and cam_dir.name != camera):
            continue
        for kind in ("daily", "yearly", "events"):
            kind_dir = cam_dir / kind
            if kind_dir.is_dir() and not kind_dir.is_symlink():
                yield from sorted(kind_dir.glob("*.mp4"))


def backfill_sidecars(cfg, camera=None, detail=None):
    """Make the poster and sprite for every existing video that lacks one.
    Idempotent: a video that has both is left alone. The frame-clock file is
    NOT backfilled (the frames it needs are usually pruned by now). Returns
    (videos_touched, files_made). `detail` is storage.sprite_detail unless given."""
    touched = made = 0
    if detail is None:
        detail = sprite_detail_setting(cfg, warn=log.warning)
    for video in iter_videos(cfg, camera):
        todo = [(s, fn) for s, fn in ((".jpg", make_poster),
                                      (".sprite.jpg", lambda v: make_sprite(v, detail)))
                if not sidecar_path(video, s).is_file()]
        if not todo:
            continue
        touched += 1
        for _suffix, fn in todo:
            try:
                made += 1 if fn(video) else 0
            except Exception:
                log.exception("thumbnail backfill failed for %s", video.name)
    return touched, made


def redo_sprites(cfg, camera=None, progress=None):
    """Remake the hover-preview sprite of every existing video with the current
    storage.sprite_detail, and make the poster of any video that has none (a
    redo is what someone presses to get previews, so a card must not be left
    blank; an existing poster is kept: the detail setting does not change it).
    Frames files are not touched. Each image is written through `<name>.….part`
    and renamed into place only once it exists, so a failure leaves the old
    sprite in place. `progress(done, total, camera_name)` is called before each
    video. Returns (videos, remade, failed) for the sprites."""
    detail = sprite_detail_setting(cfg, warn=log.warning)
    videos = list(iter_videos(cfg, camera))
    remade = failed = posters = 0
    for done, video in enumerate(videos, start=1):
        if progress:
            progress(done, len(videos), video.parent.parent.name)
        if not sidecar_path(video, ".jpg").is_file():
            try:
                posters += 1 if make_poster(video) else 0
            except Exception:
                log.exception("poster for %s failed during the preview redo", video.name)
        try:
            if make_sprite(video, detail):
                remade += 1
            else:
                failed += 1
        except Exception:
            failed += 1
            log.exception("preview redo failed for %s", video.name)
    if posters:
        log.info("preview redo also made %d missing poster(s)", posters)
    return len(videos), remade, failed


class PreviewRedoFailed(Exception):
    """A redo that had videos to do and remade none of them: something
    systematic (ffmpeg missing or broken), not one bad video."""


def _redo_with_status(cfg, camera):
    """redo_sprites under a build-status indicator ("12 of 311 · front"), with
    no build-history line: this is not a video build. Remaking NONE of the
    videos it had is a failure (the header shows it, a queued request stays for
    the next night, the CLI exits non-zero); a few videos failing is not (each
    keeps its old sprite and is logged)."""
    with build_status(cfg, "thumbs", camera or "all cameras", history=False) as heartbeat:
        def beat(done, total, cam):
            heartbeat(f"{done} of {total} · {cam}")
        total, remade, failed = redo_sprites(cfg, camera, progress=beat)
        if total and not remade:
            raise PreviewRedoFailed(f"no hover preview could be remade ({failed} of {total} failed)")
        return total, remade, failed


def run_requested_sprite_redo(cfg):
    """The queued "redo tonight" request, if any: run it, and delete the request
    only after it has run to the end (an exception leaves it for the next night).
    A video whose sprite could not be remade is logged and keeps its old sprite;
    it does not keep the request alive forever."""
    request = read_sprite_redo_request(cfg)
    if not request["queued"]:
        return
    camera = request.get("camera")
    names = [c["name"] for c in cfg.get("cameras") or []]
    if camera and camera not in names:
        log.warning("queued preview redo names a camera that is not configured; redoing all cameras")
        camera = None
    total, remade, failed = _redo_with_status(cfg, camera)
    log.info("preview redo: %d video(s), %d remade, %d failed", total, remade, failed)
    clear_sprite_redo_request(cfg)


def _unbuilt_day_candidates(cfg, today):
    """Camera-days that have frames but no daily video and are not yet given up
    on, oldest first, as (date, camera name, attempts so far). Only days before
    yesterday: yesterday is the day the normal build just did (or does next), and
    a failure there is retried the next night. Counts files, decodes nothing."""
    names = [str((c or {}).get("name")) for c in cfg.get("cameras") or []]
    cutoff = today - dt.timedelta(days=1)
    counts = read_daily_retries(cfg)
    limit = daily_retry_attempts(cfg)
    found = []
    for name in names:
        cam_dir = snapshots_dir(cfg) / name
        if not cam_dir.is_dir():
            continue
        for day_dir in cam_dir.iterdir():
            try:
                date = dt.date.fromisoformat(day_dir.name)
            except ValueError:
                continue
            if not day_dir.is_dir() or date >= cutoff:
                continue
            if (videos_dir(cfg) / name / "daily" / f"{date.isoformat()}.mp4").exists():
                continue
            if any((day_dir / m).exists() for m in NO_VIDEO_MARKERS):
                continue
            if counts.get(f"{name}/{date.isoformat()}", 0) >= limit:
                continue
            jpgs = 0
            for f in day_dir.glob("*.jpg"):
                jpgs += 1
                if jpgs >= MIN_FRAMES:
                    break
            if jpgs < MIN_FRAMES:
                continue
            found.append((date, name, counts.get(f"{name}/{date.isoformat()}", 0)))
    found.sort()
    return found


def retry_unbuilt_days(cfg, today=None):
    """Retry camera-days that have frames but no daily video (RL-30).

    Nothing else retries a build that was killed (out of memory) or hit a full
    disk, and capture's prune guard keeps such a day's frames forever. Two kinds:
      - inside daily-video retention: build it like the nightly build does, at
        most daily_video.retry_per_night per run, each at most
        daily_video.retry_attempts times (the attempt is written down BEFORE the
        build, so a killed process still counts);
      - past retention (no video would be kept): archive the yearly frames only,
        then drop a marker so capture may prune the frames. Cheap, so not capped.
    Returns (built, archived) counts."""
    today = today or local_today(build_timezone(cfg))
    retention = cfg["daily_video"].get("retention_days", 0) or 0
    keep_from = today - dt.timedelta(days=retention) if retention else None
    cap = daily_retry_per_night(cfg)
    counts = read_daily_retries(cfg)
    built = archived = started = 0
    for date, name, _attempts in _unbuilt_day_candidates(cfg, today):
        key = f"{name}/{date.isoformat()}"
        day_dir = snapshots_dir(cfg) / name / date.isoformat()
        if keep_from is not None and date < keep_from:
            frames = usable_frames(day_frames(cfg, name, date), f"{name} {date}")
            if len(frames) < MIN_FRAMES:
                log.warning("%s: %s is past daily-video retention but has too few readable "
                            "frames to archive; leaving it", name, date)
                continue
            try:
                archive_yearly_frames(cfg, name, date, frames)
                (day_dir / YEARLY_ARCHIVED_MARKER).write_text("", encoding="utf-8")
            except OSError:
                # No marker without a finished archive; the next night tries again.
                log.exception("%s: could not archive the yearly frames for %s", name, date)
                continue
            archived += 1
            log.info("%s: %s is past daily-video retention; yearly frames archived", name, date)
            continue
        if started >= cap:
            continue
        started += 1
        counts[key] = counts.get(key, 0) + 1
        write_daily_retries(cfg, counts)
        cam = next(c for c in cfg["cameras"] if str(c.get("name")) == name)
        t0 = time.time()
        log.info("%s: retrying the missing daily video for %s (attempt %d)", name, date, counts[key])
        try:
            build_camera_day(cfg, cam, date, season_metadata(cfg, date))
        except Exception:
            log.exception("%s: retry of the daily build for %s failed", name, date)
        video = videos_dir(cfg) / name / "daily" / f"{date.isoformat()}.mp4"
        ok = video.exists()
        record_history(cfg, "daily", date.isoformat(), [name], ok, time.time() - t0,
                       None if ok else "retry_failed", retry=True)
        built += ok
    # Drop entries that are done (video exists) or moot (folder gone).
    live = {k: v for k, v in counts.items()
            if (snapshots_dir(cfg) / k.split("/", 1)[0] / k.split("/", 1)[-1]).is_dir()
            and not (videos_dir(cfg) / k.split("/", 1)[0] / "daily"
                     / f"{k.split('/', 1)[-1]}.mp4").exists()}
    if live != read_daily_retries(cfg):
        write_daily_retries(cfg, live)
    return built, archived


def nightly_maintenance(cfg):
    """Housekeeping that rides at the end of the nightly daily build, inside its
    build lock: retry camera-days that have frames but no video, backfill missing
    thumbnails, run a queued preview redo, sweep orphaned sidecars. A failure is
    logged and never changes the build's outcome."""
    try:
        built, archived = retry_unbuilt_days(cfg)
        if built or archived:
            log.info("retry of unbuilt days: %d video(s) built, %d day(s) archived only",
                     built, archived)
    except Exception:
        log.exception("retry of unbuilt days failed (the daily build is unaffected)")
    try:
        touched, made = backfill_sidecars(cfg)
        if touched:
            log.info("thumbnail backfill: %d video(s) needed files, %d file(s) made",
                     touched, made)
    except Exception:
        log.exception("thumbnail backfill failed (the daily build is unaffected)")
    try:
        run_requested_sprite_redo(cfg)
    except Exception:
        log.exception("queued preview redo failed; the request stays for the next night "
                      "(the daily build is unaffected)")
    try:
        swept = sweep_orphan_sidecars(cfg)
        if swept:
            log.info("removed %d orphaned thumbnail file(s)", swept)
    except Exception:
        log.exception("orphan sidecar sweep failed (the daily build is unaffected)")


def cmd_thumbs(cfg, args):
    if getattr(args, "redo", False):
        try:
            total, remade, failed = _redo_with_status(cfg, args.camera)
        except PreviewRedoFailed as exc:
            log.error("preview redo failed: %s", exc)
            sys.exit(1)
        log.info("preview redo: %d video(s), %d remade, %d failed", total, remade, failed)
        return
    touched, made = backfill_sidecars(cfg, args.camera)
    swept = sweep_orphan_sidecars(cfg)
    log.info("thumbnails: %d video(s) needed files, %d file(s) made, %d orphan(s) removed",
             touched, made, swept)


DEFAULT_MAX_BITRATE_MBPS = 30

X264_PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast",
                "medium", "slow", "slower", "veryslow")


def build_video(frames, out_path: Path, *, fps, crf, deflicker_size, max_height=0,
                max_bitrate_mbps=0, metadata=None, preset="medium", progress=None,
                frame_clock=None, sprite_detail="fast"):
    """Encode an ordered list of JPEGs into an mp4.

    Frames are hardlinked (copy fallback) into a temp dir as a numbered
    sequence — ffmpeg's image2 demuxer is the most reliable input method on
    Windows, where glob patterns aren't supported. The temp dir lives next to
    the output, NOT in the system temp: /tmp is often a small tmpfs that a
    day's worth of frames overflows, and staying on the snapshots' filesystem
    lets the hardlinks succeed so nothing is copied at all.

    `metadata` (e.g. {"season": "summer"}) is written as MP4 metadata tags —
    readable with `ffprobe` or exiftool, same spirit as the JPEG comment tags
    embedded on frames.

    `preset` trades libx264 encode speed against compression efficiency —
    slower presets produce a smaller file at the same crf, at the cost of
    more CPU time. `medium` is ffmpeg's own default and this project's
    long-standing behavior; falls back to it if given anything not in
    X264_PRESETS rather than passing a bad value through to ffmpeg.

    `max_bitrate_mbps` caps the bitrate (0 = uncapped, CRF alone decides).
    Timelapse frames change everywhere at once -- clouds, foliage, light -- so
    CRF alone puts a high-resolution camera at 100+ Mbps, far more than the
    web UI can stream to a browser without stalling and dropping frames.

    `frame_clock` ({"date": "YYYY-MM-DD", "tz": name-or-None}) makes the build
    write `<name>.frames.json` (the local clock time of every frame, in video
    order) beside the video; yearly videos pass nothing and get none. The poster
    and hover sprite (RL-19) are always made once the mp4 is in place; a sidecar
    failure is logged and never fails the build. `sprite_detail` ("fast" or
    "exact", storage.sprite_detail) is passed in by the caller, as `frame_clock`
    is, so this function never reads the config itself.
    """
    if preset not in X264_PRESETS:
        log.warning("unknown preset %r, falling back to medium", preset)
        preset = "medium"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="timelapse_", dir=out_path.parent) as tmp:
        tmp = Path(tmp)
        for i, src in enumerate(frames):
            dst = tmp / f"{i:06d}.jpg"
            try:
                os.link(src, dst)
            except OSError:
                shutil.copy2(src, dst)

        filters = []
        # Scale BEFORE deflicker. deflicker buffers `size` whole frames, and
        # buffering them at source resolution is what dominates this filter
        # graph's memory: a 5120x1920 camera holds ~147 MB in the window
        # alone, which on a small host pushes the encode into swap and makes
        # the build I/O-bound rather than CPU-bound. Downscaling first roughly
        # halves that. It is smoothing exposure flicker between frames, which
        # works the same after a resize.
        if max_height:
            filters.append(f"scale=-2:min(ih\\,{max_height})")
        if deflicker_size and deflicker_size > 1:
            filters.append(f"deflicker=mode=pm:size={deflicker_size}")
        filters.append("format=yuv420p")

        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning", "-y",
            "-framerate", str(fps),
            "-i", str(tmp / "%06d.jpg"),
            "-vf", ",".join(filters),
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
        ]
        if max_bitrate_mbps and max_bitrate_mbps > 0:
            # bufsize at 2x maxrate: lets a busy stretch borrow from quiet
            # ones while keeping the average a browser has to stream bounded.
            cmd += ["-maxrate", f"{max_bitrate_mbps}M",
                    "-bufsize", f"{max_bitrate_mbps * 2}M"]
        for key, value in (metadata or {}).items():
            cmd += ["-metadata", f"{key}={value}"]
        # use_metadata_tags: the mov/mp4 muxer otherwise only writes a fixed
        # whitelist of "known" keys (comment, artist, ...) and silently drops
        # anything else, including custom keys like "season".
        movflags = "+faststart+use_metadata_tags" if metadata else "+faststart"
        # Encode to a temp name and rename in only once the result is verified.
        # ffmpeg writes its output in place, so encoding straight to out_path
        # publishes a half-written file for the whole run -- long enough for
        # prune_old_snapshots to accept it as "built" and delete the source
        # frames while they are still being read.
        part_path = out_path.with_name(out_path.name + ".part")
        # -f mp4 is required, not decorative: ffmpeg picks its muxer from the
        # output extension, and ".part" maps to nothing ("Unable to choose an
        # output format"). The suffix has to stay non-.mp4 so a half-written
        # file never matches the *.mp4 globs the web UI and pruning walk.
        cmd += ["-movflags", movflags, "-f", "mp4", str(part_path)]
        try:
            run_ffmpeg(cmd, total=len(frames), progress=progress)

            # The image2 demuxer stops at the first frame it cannot decode and
            # still exits 0, so a single corrupt JPEG yields a truncated video
            # that looks like a clean build. Check what actually came out.
            # deflicker buffers a window, so allow for that many frames.
            encoded = probe_frame_count(part_path)
            tolerance = max(1, deflicker_size or 0)
            if encoded is not None and encoded < len(frames) - tolerance:
                raise RuntimeError(
                    f"encoded only {encoded} of {len(frames)} frames -- an "
                    f"unreadable input frame stopped the encode early")
            size_mb = part_path.stat().st_size / 1e6
            os.replace(part_path, out_path)
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise
    log.info("wrote %s (%d frames, %.1f MB)", out_path, len(frames), size_mb)
    finish_sidecars(out_path, frames, frame_clock, sprite_detail)


def max_bitrate_mbps(cfg):
    """daily_video.max_bitrate_mbps, shared by every video kind the way
    max_height is. Absent means the 30 Mbps default, not uncapped: installs
    that predate the setting were producing videos too heavy to stream."""
    return cfg["daily_video"].get("max_bitrate_mbps", DEFAULT_MAX_BITRATE_MBPS)


def usable_frame(path) -> bool:
    """False for a frame ffmpeg cannot possibly decode: empty, or not a JPEG.

    The image2 demuxer stops at the first such frame, so one of these in a
    build's input fails the whole encode. A disk that filled up before
    snapshots were written atomically left 0-byte frames behind, and copies of
    them reached the permanent yearly archive -- where, unlike a day's
    snapshots, nothing ever ages them out.
    """
    try:
        with open(path, "rb") as f:
            return f.read(2) == b"\xff\xd8"
    except OSError:
        return False


def usable_frames(frames, what):
    """Drop unusable frames with one warning, so they cost a frame, not a build."""
    good, bad = [], []
    for f in frames:
        (good if usable_frame(f) else bad).append(f)
    if bad:
        bad = [f.name for f in bad]
        log.warning("%s: skipping %d unreadable frame(s) (empty or not a JPEG): %s%s",
                    what, len(bad), ", ".join(bad[:5]), " ..." if len(bad) > 5 else "")
    return good


def _jpeg_size(path):
    """Read width and height from the JPEG frame header without decoding pixels."""
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"\xff\xd8":
                return None
            while f.read(1) == b"\xff":
                marker = f.read(1)
                while marker == b"\xff":
                    marker = f.read(1)
                if marker in (b"", b"\xda", b"\xd9"):  # scan data or end of image
                    return None
                length = int.from_bytes(f.read(2), "big")
                if length < 2:
                    return None
                if marker in (b"\xc0", b"\xc1", b"\xc2"):  # baseline, extended, progressive
                    header = f.read(5)
                    if length < 7 or len(header) != 5:
                        return None
                    height = int.from_bytes(header[1:3], "big")
                    width = int.from_bytes(header[3:5], "big")
                    return (width, height) if width and height else None
                f.seek(length - 2, os.SEEK_CUR)
    except OSError:
        return None
    return None


def _consistent_frames(frames, what):
    """A size change resets ffmpeg's deflicker window, losing buffered frames."""
    sizes = [_jpeg_size(f) for f in frames]
    counts = Counter(size for size in sizes if size is not None)
    if len(counts) < 2:
        return frames
    # The first frame can itself be a sub-stream snapshot. Leave unknown
    # headers to the decoder and the existing post-encode check.
    target, _ = counts.most_common(1)[0]
    kept = [f for f, size in zip(frames, sizes) if size is None or size == target]
    log.warning("%s: skipping %d frame(s) outside the usual %dx%d resolution",
                what, len(frames) - len(kept), *target)
    return kept


def select_evenly(frames, n):
    """N frames evenly spaced across the list (chunk midpoints)."""
    if n <= 0 or n >= len(frames):
        return list(frames)
    return [frames[int((k + 0.5) * len(frames) / n)] for k in range(n)]


def archive_yearly_frames(cfg, cam_name, date, frames):
    """Copy an hourly-ish subset of the day's frames into the permanent
    yearly archive, named MM-DD_HHMMSS.jpg so the yearly build can select
    by time of day. Re-running a build replaces that day's archive."""
    per_day = cfg["yearly"].get("archive_frames_per_day", 24)
    picks = select_evenly(frames, per_day)
    out_dir = yearly_frames_dir(cfg) / cam_name / str(date.year)
    out_dir.mkdir(parents=True, exist_ok=True)
    day = date.strftime("%m-%d")
    for old in out_dir.glob(f"{day}*.jpg"):
        old.unlink()
    for src in picks:
        # Copy under a temp name and rename in, as capture does: a copy that
        # dies on a full disk must leave nothing, not a 0-byte .jpg that sits
        # in the archive forever. The suffix keeps it out of the *.jpg globs.
        dst = out_dir / f"{day}_{src.stem}.jpg"
        part = dst.with_name(dst.name + ".part")
        try:
            shutil.copy2(src, part)
            os.replace(part, dst)
        finally:
            part.unlink(missing_ok=True)
    log.info("%s: archived %d yearly frame(s) for %s", cam_name, len(picks), date)


def parse_window(spec):
    """'HH:MM-HH:MM' -> (start_secs, end_secs), or None for empty/missing."""
    if not spec:
        return None
    start, end = spec.split("-")

    def secs(t):
        hour, minute = t.strip().split(":")
        return int(hour) * 3600 + int(minute) * 60

    return secs(start), secs(end)


def select_video_frames(archived, yearly_cfg):
    """Pick the frames for the yearly video from a year's archive:
    group per day, filter to the daylight window, take N evenly spaced."""
    window = parse_window(yearly_cfg.get("video_window"))
    per_day = yearly_cfg.get("video_frames_per_day", 10)

    by_day = {}
    for f in archived:
        by_day.setdefault(f.stem[:5], []).append(f)  # key: "MM-DD"

    picked = []
    for day in sorted(by_day):
        frames = sorted(by_day[day])
        if window:
            in_window = []
            for f in frames:
                parts = f.stem.split("_", 1)
                if len(parts) == 2 and len(parts[1]) == 6 and parts[1].isdigit():
                    if window[0] <= frame_seconds_of(parts[1]) <= window[1]:
                        in_window.append(f)
                else:
                    in_window.append(f)  # legacy MM-DD.jpg: keep
            frames = in_window or frames  # never drop a whole day
        picked.extend(select_evenly(frames, per_day))
    return picked


def frame_seconds_of(hhmmss: str) -> int:
    return int(hhmmss[0:2]) * 3600 + int(hhmmss[2:4]) * 60 + int(hhmmss[4:6])


def day_frames(cfg, cam_name, date):
    day_dir = snapshots_dir(cfg) / cam_name / date.isoformat()
    if not day_dir.is_dir():
        return []
    return sorted(day_dir.glob("*.jpg"))


def season_metadata(cfg, date):
    """{"season": "summer"} if events.season_enabled, else None. Best-effort —
    a lookup failure never blocks the video build it's attached to."""
    if not (cfg.get("events") or {}).get("season_enabled"):
        return None
    try:
        import events as events_mod
        ecfg = cfg["events"]
        lat = None
        try:
            lat, _ = events_mod.resolve_location(ecfg)
        except Exception:
            pass  # season_for_date defaults to Northern Hemisphere without one
        ephem_dir = cfg["storage"]["root"] / "ephemeris"
        return {"season": events_mod.season_for_date(date, ephem_dir, lat)}
    except Exception:
        log.exception("season metadata lookup failed")
        return None


def cmd_daily(cfg, args):
    start = time.time()
    tz = build_timezone(cfg)
    dl = cfg["capture"].get("daylight_window") or {}
    night = bool(dl.get("enabled")) and (dl.get("mode") or "day").strip().lower() == "night"
    if night and args.date is None:
        # In night mode the capture service triggers each night's build once the
        # dawn window closes (a night isn't complete at the fixed nightly-timer
        # time), so the scheduled/default build is a no-op. An explicit --date
        # (what the capture service passes) still builds.
        log.info("night mode: daily builds run when each night ends (capture "
                 "service). Skipping default build — pass --date to force one.")
        return
    date = resolve_date(args.date, tz)
    season = season_metadata(cfg, date)
    failed = []
    try:
        with build_status(cfg, "daily", date) as heartbeat:
            cameras = selected_cameras(cfg, args.camera)
            heartbeat.cameras = [c["name"] for c in cameras]
            heartbeat.failed = failed
            for index, cam in enumerate(cameras, start=1):
                # Reported as "2 of 3 · front-yard · 640/785 (82%)". The
                # camera counter is the coarse progress; ffmpeg's own frame
                # count fills in how far through the current encode we are.
                # Defaults bind cam/index per iteration rather than late.
                def beat(done=None, total=None, _cam=cam, _index=index):
                    detail = f"{_index} of {len(cameras)} · {_cam['name']}"
                    if done is not None and total:
                        detail += f" · {done}/{total} ({round(100 * done / total)}%)"
                    heartbeat(detail)

                try:
                    beat()
                    build_camera_day(cfg, cam, date, season, progress=beat)
                except Exception:
                    # One camera's unreadable frame must not cost every camera
                    # after it in the list. Record it and carry on; the build
                    # still fails at the end, so the status file and the exit
                    # code stay honest about what happened.
                    log.exception("%s: daily build failed for %s (continuing with "
                                  "the remaining cameras)", cam["name"], date)
                    failed.append(cam["name"])

            events_started = time.time()
            try:
                build_event_videos(cfg, date, args.camera)
            except Exception:
                log.exception("event video build failed (daily videos are unaffected)")
                record_history(cfg, "event", date.isoformat(), heartbeat.cameras, False,
                               time.time() - events_started, "events_failed")

            try:
                for cam in selected_cameras(cfg, args.camera):
                    prune_daily_videos(cfg, cam["name"])
                prune_event_videos(cfg)
            except Exception:
                log.exception("video retention pruning failed (build is unaffected)")

            if failed:
                raise RuntimeError("daily build failed for: " + ", ".join(failed))
    finally:
        # Runs even when the build failed. The Storage tab reads what
        # write_stats() produces, so letting a failure skip it leaves the UI
        # frozen on stale numbers for as long as builds keep failing -- exactly
        # when accurate free space matters most.
        elapsed = time.time() - start
        log.info("daily build for %s finished in %.1f min%s", date, elapsed / 60,
                 f" ({len(failed)} camera(s) failed)" if failed else "")
        try:
            record_build_time(cfg, date, elapsed)
        except Exception:
            log.exception("build time recording failed")

        try:
            import storage_stats
            storage_stats.write_stats(cfg)
        except Exception:
            log.exception("storage stats update failed (daily videos are unaffected)")

        # Last, and after `elapsed` is taken, so a night of retries or thumbnail
        # backfill never inflates the recorded build time, and a maintenance step
        # that gets the process killed (a retry can run out of memory) cannot
        # also cost this night's build-time record or storage stats. Still inside
        # the build lock.
        nightly_maintenance(cfg)


def build_camera_day(cfg, cam, date, season, progress=None):
    """Build one camera's daily video for `date`, then archive its yearly frames.

    Split out of cmd_daily so each camera can be isolated behind its own
    try/except -- see the caller.
    """
    # Filtered once here so neither the daily video nor the yearly archive
    # ever sees a frame ffmpeg cannot read.
    frames = usable_frames(day_frames(cfg, cam["name"], date), f"{cam['name']} {date}")
    if len(frames) < MIN_FRAMES:
        log.warning("%s: only %d frame(s) for %s, skipping", cam["name"], len(frames), date)
        return
    tags = daily_exclusion_tags(cfg, cam)
    daily_frames = frames_outside_spans(cfg, date, frames, tags) if tags else frames
    dropped = len(frames) - len(daily_frames)
    if dropped:
        log.info("%s: excluded %d event-burst frame(s) from the daily video for %s "
                 "(daily_video.include_events is off); the yearly archive keeps them",
                 cam["name"], dropped, date)
    d = cfg["daily_video"]
    if (d.get("deflicker_size") or 0) > 1:
        daily_frames = _consistent_frames(daily_frames, f"{cam['name']} {date}")
    if len(daily_frames) < MIN_FRAMES:
        # Daily exclusions do not apply to the yearly archive.
        log.warning("%s: only %d usable frame(s) for %s, skipping the daily "
                    "video (yearly frames still archived)",
                    cam["name"], len(daily_frames), date)
    else:
        out = videos_dir(cfg) / cam["name"] / "daily" / f"{date.isoformat()}.mp4"
        build_video(
            daily_frames, out,
            fps=d["fps"], crf=d["crf"],
            deflicker_size=d.get("deflicker_size", 0),
            max_height=d.get("max_height", 0),
            max_bitrate_mbps=max_bitrate_mbps(cfg),
            preset=d.get("preset", "medium"),
            metadata=season,
            progress=progress,
            frame_clock={"date": date.isoformat(), "tz": events.resolve_timezone(cfg)},
            sprite_detail=sprite_detail_setting(cfg, warn=log.warning),
        )
    archive_yearly_frames(cfg, cam["name"], date, frames)


def record_build_time(cfg, date, seconds, keep_last=60):
    """Append this build's duration to a small rolling history file, used to
    compute the "average build time" shown in the Storage tab."""
    path = cfg["storage"]["root"] / "build_times.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"date": date.isoformat(),
             "run_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             "seconds": round(seconds, 1)}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if len(lines) > keep_last:
        path.write_text("\n".join(lines[-keep_last:]) + "\n", encoding="utf-8")


def prune_daily_videos(cfg, cam_name):
    """Delete a camera's daily videos older than daily_video.retention_days.

    Unlike snapshots, a pruned daily video is not re-buildable — by the time
    it's old enough to prune, its source frames are long gone (snapshot
    retention is measured in days, this in days-to-years).
    """
    days = cfg["daily_video"].get("retention_days", 0)
    if not days:
        return
    cutoff = dt.date.today() - dt.timedelta(days=days)
    daily_dir = videos_dir(cfg) / cam_name / "daily"
    if not daily_dir.is_dir():
        return
    for f in daily_dir.glob("*.mp4"):
        try:
            file_date = dt.date.fromisoformat(f.stem)
        except ValueError:
            continue
        if file_date < cutoff:
            remove_video_files(f)
            log.info("%s: pruned daily video %s (older than %d days)",
                      cam_name, f.name, days)


def prune_yearly_videos(cfg, cam_name):
    """Delete a camera's yearly videos older than yearly.retention_years.

    Only the rendered .mp4 is deleted — the archived frames it was built from
    are never pruned, so a deleted year can be regenerated any time with
    `build_timelapse.py yearly --year YYYY`.
    """
    years = cfg["yearly"].get("retention_years", 0)
    if not years:
        return
    cutoff_year = dt.date.today().year - years
    yearly_dir = videos_dir(cfg) / cam_name / "yearly"
    if not yearly_dir.is_dir():
        return
    for f in yearly_dir.glob("*.mp4"):
        try:
            year = int(f.stem)
        except ValueError:
            continue
        if year < cutoff_year:
            remove_video_files(f)
            log.info("%s: pruned yearly video %s (older than %d years; frames are "
                      "kept forever — rebuild any time with `yearly --year %d`)",
                      cam_name, f.name, years, year)


def prune_event_videos(cfg):
    """Delete event clips older than events_video.retention_days, then drop
    their entries from the events.jsonl index so it stays in sync with disk.
    """
    days = cfg.get("events_video", {}).get("retention_days", 0)
    if days:
        cutoff = dt.date.today() - dt.timedelta(days=days)
        for cam in cfg["cameras"]:
            events_dir = videos_dir(cfg) / cam["name"] / "events"
            if not events_dir.is_dir():
                continue
            for f in events_dir.glob("*.mp4"):
                try:
                    file_date = dt.date.fromisoformat(f.stem[:10])
                except ValueError:
                    continue
                if file_date < cutoff:
                    remove_video_files(f)
                    log.info("%s: pruned event video %s (older than %d days)",
                              cam["name"], f.name, days)

    sync_events_index(cfg)


def sync_events_index(cfg):
    """Drop events.jsonl entries whose clip is no longer on disk. Returns the
    number dropped.

    Two things remove clips behind the index's back — age pruning above, and a
    manual delete from the web UI — so both call this rather than each growing
    its own copy of the reconciliation.
    """
    index_path = cfg["storage"]["root"] / "events.jsonl"
    if not index_path.exists():
        return 0
    kept, dropped = [], 0
    for line in index_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if (videos_dir(cfg) / entry["video"]).exists():
            kept.append(entry)
        else:
            dropped += 1
    if dropped:
        with open(index_path, "w", encoding="utf-8") as f:
            for entry in kept:
                f.write(json.dumps(entry) + "\n")
    return dropped


def tag_spans(cfg, date, tag, gap_minutes=None):
    """Reconstruct when a tag was active on a date from the conditions log.

    The log records tag-set *changes*, so state at midnight is seeded from
    the last entry of the previous day's file.

    `gap_minutes` resolves itself (via common.event_gap_minutes) when not
    given explicitly, so both callers — build_event_videos and (post
    daily-video-event-frames) frames_outside_spans — agree per tag without
    either needing to remember to pass it. The explicit parameter stays for
    one-off overrides and manual testing.
    """
    if gap_minutes is None:
        gap_minutes = event_gap_minutes(cfg, tag)
    cond_dir = cfg["storage"]["root"] / "conditions"

    def entries(day):
        path = cond_dir / f"{day.isoformat()}.jsonl"
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                # A half-written line -- what a full disk leaves behind on
                # an append. Skip it rather than letting one bad line raise
                # and take out event building for the entire date.
                log.warning("skipping unparseable line in %s: %.80s",
                            path.name, line)
        return out

    day_start = dt.datetime.combine(date, dt.time.min)

    active_since = None
    prev = entries(date - dt.timedelta(days=1))
    if prev and tag in prev[-1]["tags"]:
        active_since = day_start

    spans = []
    for entry in entries(date):
        ts = dt.datetime.strptime(entry["ts"], "%Y-%m-%d %H:%M:%S")
        has = tag in entry["tags"]
        if has and active_since is None:
            active_since = ts
        elif not has and active_since is not None:
            spans.append((active_since, ts))
            active_since = None
    if active_since is not None:
        # A span still active at the end of the log gets closed at 23:59:59
        # rather than midnight ("000000") — the frame filter below is a
        # string comparison of HHMMSS stems, so a "000000" upper bound can
        # never match any frame and an event still running at midnight would
        # otherwise produce zero frames and no clip.
        spans.append((active_since, dt.datetime.combine(date, dt.time.max)))

    merged = []
    for start, end in spans:
        if merged and (start - merged[-1][1]).total_seconds() <= gap_minutes * 60:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def daily_exclusion_tags(cfg, cam):
    """Tags whose active spans represent *extra* frames for this camera, and
    should therefore be left out of its daily video.

    Empty (= exclude nothing) in three cases, each for a different reason:
      * the camera is set to include event frames — nothing to exclude;
      * the camera has events_enabled: false — it never bursts, so its frames
        during a site-wide storm are ordinary cadence frames and dropping them
        would gouge a hole in an unaffected camera's day;
      * the burst interval isn't actually faster than this camera's own
        interval — a misconfiguration, but one where no extra frames exist to
        remove and exclusion would silently delete a chunk of a normal day.

    Note this is events.burst_tags, NOT events_video.tags: burst_tags is what
    capture.py speeds up for, so it's exactly the set that produces extra
    frames. events_video.tags is an independent list of what gets its own clip
    and legitimately includes non-burst tags like moon phases.
    """
    if camera_include_events_in_daily(cfg, cam) or not camera_events_enabled(cfg, cam):
        return []
    ecfg = cfg.get("events") or {}
    burst = ecfg.get("burst_interval_seconds")
    if burst is None or burst >= camera_interval_seconds(cfg, cam):
        return []
    return events.effective_tags(cfg, "burst_tags")


def frames_outside_spans(cfg, date, frames, tags):
    """`frames` minus any whose HHMMSS stem falls inside an active span of
    `tags` on `date`. Same span reconstruction (and 20-minute gap merge) the
    event clips use, so a frame is excluded from the daily video exactly when
    it's inside the span that produced an event clip."""
    windows = []
    for tag in tags:
        for start, end in tag_spans(cfg, date, tag):
            windows.append((start.strftime("%H%M%S"), end.strftime("%H%M%S")))
    if not windows:
        return list(frames)
    return [f for f in frames
            if not any(lo <= f.stem <= hi for lo, hi in windows)]


def pad_to_min_frames(all_frames, start_hhmmss, end_hhmmss, min_frames):
    """Frames for a tagged span, padded outward (alternating before/after) to
    at least `min_frames` when the span itself is shorter than that.

    Every triggered event gets a clip at least `min_frames` long instead of
    being skipped for being brief — padding is pulled from the rest of the
    camera's day and never crosses the day's boundary. If the whole day
    doesn't have `min_frames` frames, returns everything available rather
    than padding forever. Returns [] only when the span itself matched no
    frames at all (e.g. the camera was offline for the whole event) — there's
    nothing to anchor a clip on in that case.
    """
    indices = [i for i, f in enumerate(all_frames) if start_hhmmss <= f.stem <= end_hhmmss]
    if not indices:
        return []
    lo, hi = indices[0], indices[-1]
    deficit = min_frames - (hi - lo + 1)
    grow_low = True
    while deficit > 0 and (lo > 0 or hi < len(all_frames) - 1):
        if grow_low and lo > 0:
            lo -= 1
            deficit -= 1
        elif not grow_low and hi < len(all_frames) - 1:
            hi += 1
            deficit -= 1
        elif lo > 0:
            lo -= 1
            deficit -= 1
        elif hi < len(all_frames) - 1:
            hi += 1
            deficit -= 1
        grow_low = not grow_low
    return all_frames[lo:hi + 1]


def build_event_videos(cfg, date, camera=None):
    ev = cfg.get("events_video") or {}
    tags = events.effective_tags(cfg, "video_tags")
    if not tags:
        return
    min_frames = event_min_frames(cfg)
    index_path = cfg["storage"]["root"] / "events.jsonl"

    # Drop stale index entries for this date before re-adding (rebuild-safe)
    index = []
    if index_path.exists():
        index = [json.loads(line) for line in index_path.read_text(encoding="utf-8").splitlines()
                 if line.strip() and json.loads(line).get("date") != date.isoformat()]

    deflicker_by_tag = ev.get("deflicker_by_tag") or {}
    default_deflicker = ev.get("deflicker_size", 0)
    season = season_metadata(cfg, date)

    for cam in selected_cameras(cfg, camera):
        if not camera_events_enabled(cfg, cam):
            log.info("%s: events_enabled is false, skipping event videos", cam["name"])
            continue
        all_frames = day_frames(cfg, cam["name"], date)
        for tag in tags:
            for i, (start, end) in enumerate(tag_spans(cfg, date, tag)):
                frames = pad_to_min_frames(
                    all_frames, start.strftime("%H%M%S"), end.strftime("%H%M%S"), min_frames)
                if not frames:
                    continue
                suffix = f"-{i + 1}" if i else ""
                out = (videos_dir(cfg) / cam["name"] / "events"
                       / f"{date.isoformat()}_{tag}{suffix}.mp4")
                build_video(
                    frames, out,
                    fps=ev.get("fps", 30), crf=ev.get("crf", 20),
                    # deflicker defaults to off (storm's lightning flashes
                    # would get smoothed away) but is configurable per tag —
                    # e.g. snow has no lightning to protect
                    deflicker_size=deflicker_by_tag.get(tag, default_deflicker),
                    max_height=cfg["daily_video"].get("max_height", 0),
                    max_bitrate_mbps=max_bitrate_mbps(cfg),
                    preset=ev.get("preset", "medium"),
                    metadata=season,
                    frame_clock={"date": date.isoformat(), "tz": events.resolve_timezone(cfg)},
                    sprite_detail=sprite_detail_setting(cfg, warn=log.warning),
                )
                index.append({
                    "date": date.isoformat(), "tag": tag, "camera": cam["name"],
                    "video": f"{cam['name']}/events/{out.name}",
                    "start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"),
                    "frames": len(frames),
                })

    with open(index_path, "w", encoding="utf-8") as f:
        for entry in index:
            f.write(json.dumps(entry) + "\n")


def cmd_events(cfg, args):
    date = resolve_date(args.date, build_timezone(cfg))
    started = time.time()
    cameras = [c["name"] for c in selected_cameras(cfg, args.camera)]
    try:
        build_event_videos(cfg, date, args.camera)
    except BaseException:
        record_history(cfg, "event", date.isoformat(), cameras, False,
                       time.time() - started, "failed")
        raise
    record_history(cfg, "event", date.isoformat(), cameras, True, time.time() - started)


def cmd_yearly(cfg, args):
    year = args.year or local_today(build_timezone(cfg)).year
    # Don't render a yearly video from just a handful of days — a couple of
    # days is a ~2-second clip that's more confusing than useful. Wait until
    # this many distinct days have been archived (0 = render as soon as there
    # are any frames). --force overrides it for an intentional early build.
    failed = []
    with build_status(cfg, "yearly", year) as heartbeat:
        cameras = selected_cameras(cfg, args.camera)
        heartbeat.cameras = [c["name"] for c in cameras]
        heartbeat.failed = failed
        for index, cam in enumerate(cameras, start=1):
            def beat(done=None, total=None, _cam=cam, _index=index):
                detail = f"{_index} of {len(cameras)} · {_cam['name']}"
                if done is not None and total:
                    detail += f" · {done}/{total} ({round(100 * done / total)}%)"
                heartbeat(detail)

            # Isolated per camera for the same reason as cmd_daily: one
            # camera's bad archive must not cost every camera after it.
            try:
                beat()
                build_camera_year(cfg, cam, year, args, progress=beat)
            except Exception:
                log.exception("%s: yearly build failed for %s (continuing with "
                              "the remaining cameras)", cam["name"], year)
                failed.append(cam["name"])
        if failed:
            raise RuntimeError("yearly build failed for: " + ", ".join(failed))


def build_camera_year(cfg, cam, year, args, progress=None):
    min_days = cfg["yearly"].get("min_days_before_render", 30)
    frame_dir = yearly_frames_dir(cfg) / cam["name"] / str(year)
    archived = sorted(frame_dir.glob("*.jpg")) if frame_dir.is_dir() else []
    # Filtered before selection, not after, so a day with a bad frame still
    # contributes its full share from the frames around it.
    archived = usable_frames(archived, f"{cam['name']} {year} yearly archive")
    days_archived = len({f.stem[:5] for f in archived})  # distinct MM-DD
    if not getattr(args, "force", False) and days_archived < min_days:
        log.info("%s: %d day(s) of yearly frames for %s — holding off until %d "
                 "(yearly.min_days_before_render); pass --force to build now",
                 cam["name"], days_archived, year, min_days)
        return
    frames = select_video_frames(archived, cfg["yearly"])
    if len(frames) < MIN_FRAMES:
        log.warning("%s: only %d yearly frame(s) for %s, skipping — "
                    "run daily builds first", cam["name"], len(frames), year)
        return
    y = cfg["yearly"]
    out = videos_dir(cfg) / cam["name"] / "yearly" / f"{year}.mp4"
    build_video(
        frames, out,
        fps=y["fps"], crf=y["crf"],
        deflicker_size=y.get("deflicker_size", 0),
        max_height=cfg["daily_video"].get("max_height", 0),
        max_bitrate_mbps=max_bitrate_mbps(cfg),
        preset=y.get("preset", "medium"),
        progress=progress,
        sprite_detail=sprite_detail_setting(cfg, warn=log.warning),
    )
    try:
        prune_yearly_videos(cfg, cam["name"])
    except Exception:
        log.exception("%s: yearly video retention pruning failed", cam["name"])


def build_timezone(cfg):
    """Configured-or-auto tzinfo (or None for host) so the build's notion of
    'today'/'yesterday' matches the timezone capture used to bucket frames."""
    import events
    return tzinfo_for(events.resolve_timezone(cfg))


def resolve_date(value, tz=None) -> dt.date:
    if value in (None, "yesterday"):
        return local_today(tz) - dt.timedelta(days=1)
    if value == "today":
        return local_today(tz)
    return dt.date.fromisoformat(value)


def selected_cameras(cfg, name):
    cams = cfg["cameras"]
    if name:
        cams = [c for c in cams if c["name"] == name]
        if not cams:
            sys.exit(f"No camera named {name!r} in config")
    return cams


def main():
    # SUPPRESS: these flags are shared by the main parser and every subparser,
    # and a subparser's own default would otherwise overwrite a value given
    # BEFORE the subcommand (`--wait daily` silently didn't wait).
    shared = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    shared.add_argument("--config", help="path to config.yaml")
    shared.add_argument("--wait", action="store_true",
                        help="if another build is running, wait for it (up to "
                             "storage.build_lock_wait_minutes) instead of exiting 75")

    parser = argparse.ArgumentParser(description=__doc__, parents=[shared],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p_daily = sub.add_parser("daily", parents=[shared],
                             help="build a daily video and archive yearly frames")
    p_daily.add_argument("--date", default=None,
                         help="YYYY-MM-DD, 'today', or 'yesterday' (default). In night "
                              "mode the default is a no-op — builds are triggered by capture")
    p_daily.add_argument("--camera", default=None, help="only this camera")

    p_yearly = sub.add_parser("yearly", parents=[shared],
                              help="build the yearly video from archived frames")
    p_yearly.add_argument("--year", type=int, default=None, help="default: current year")
    p_yearly.add_argument("--camera", default=None, help="only this camera")
    p_yearly.add_argument("--force", action="store_true",
                          help="build even if fewer than yearly.min_days_before_render days exist")

    p_events = sub.add_parser("events", parents=[shared],
                              help="(re)build event videos from the conditions log")
    p_events.add_argument("--date", default="yesterday",
                          help="YYYY-MM-DD, 'today', or 'yesterday' (default)")
    p_events.add_argument("--camera", default=None, help="only this camera")

    p_thumbs = sub.add_parser("thumbs", parents=[shared],
                              help="make missing poster/sprite thumbnails for every "
                                   "existing video (idempotent; also runs after each daily build)")
    p_thumbs.add_argument("--camera", default=None, help="only this camera")
    p_thumbs.add_argument("--redo", action="store_true",
                          help="remake the hover-preview sprite of every existing video with "
                               "the current storage.sprite_detail, and make any missing poster")

    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    require_ffmpeg()
    cfg = load_config(getattr(args, "config", None))
    wait_seconds = None
    if getattr(args, "wait", False):
        wait_seconds = 60 * build_lock_wait_minutes(cfg, warn=log.warning)
    try:
        # Held across the stale cleanup and the whole command: a refused build
        # must neither clean up nor touch build_status.json (writing "idle"
        # there would hide the build that really is running).
        with build_lock(cfg, describe_command(args), wait_seconds=wait_seconds):
            try:
                cleanup_stale_build_files(cfg)
            except Exception:
                log.exception("stale build-file cleanup failed; continuing with the build")
            if args.command == "daily":
                cmd_daily(cfg, args)
            elif args.command == "events":
                cmd_events(cfg, args)
            elif args.command == "thumbs":
                cmd_thumbs(cfg, args)
            else:
                cmd_yearly(cfg, args)
    except BuildLocked as exc:
        log.warning("another build is already running%s; not starting this one",
                    holder_text(exc.holder))
        sys.exit(BUILD_LOCKED_EXIT)


if __name__ == "__main__":
    main()
