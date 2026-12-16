# Camera Availability & On-Demand Builds

The **Capture health** tab answers two questions that used to need an SSH session:
*did every camera actually capture what it was supposed to?*, and *can I
rebuild that day?*

## Availability

For each camera, for each of the last 14 days, it reports:

- **Coverage** — frames captured against frames *scheduled*, as a bar and a
  percentage.
- **Gaps** — when capture stopped, as clock times, plus the longest single
  outage.
- **A midnight-to-midnight strip** — 24 cells showing which hours lost frames,
  so a camera that drops out every night at the same time is obvious at a
  glance.
- **Reasons** — why frames were missed, when the cause was recorded.

### How the numbers are worked out

Availability is **reconstructed from the frames on disk**, not from a counter
kept by a running process. That is deliberate: it means history from before
this feature existed still reports, and a capture process that crashed or was
restarted cannot quietly zero its own numbers.

Two details do most of the work:

**The denominator is each camera's own schedule.** Expected frames are the
ticks that camera was scheduled to take — its own `interval_seconds`, gated on
its own capture window — not the number of minutes in a day. Measured against
wall-clock instead, a camera limited to daylight (or a night camera) would read
as permanently ~50% down.

**Gaps are bounded by that schedule, not just by the frames.** A gap found only
*between* two frames misses the most common real failure: a camera that stops
and never comes back has no later frame to measure against, so it would report
no gap at all — which is exactly the shape a full disk produces. Bounding the
search by the first and last scheduled tick catches an outage that runs to the
end of the day, and a day that starts late.

### Burst frames don't inflate the percentage

While a burst tag is active (see [Weather & Storm Detection](Weather-and-Storm-Detection))
capture runs faster than the camera's base interval, so a stormy day has far more
frames than were scheduled. Availability doesn't count frames. It finds the gaps
with no frames and counts the scheduled ticks inside them as missed, so a morning
of 10-second frames covers the morning and nothing else, and an afternoon with no
frames still shows as missing. This is also what Home's **Captured today** tile
shows. Before 0.8.0 it counted files, and on 2026-12-14 a morning of snow bursts
made a day with a 5.5-hour hole read 100%.

The scheduled ticks use the camera's **base** interval. Sizing them by burst
instead would mean reconstructing every burst span from the conditions log, and
would get *less* accurate exactly when that log has holes in it, which is when
you are looking at this page.

### Days whose frames are already gone

Snapshots are pruned `storage.keep_snapshots_days` after their video is built.
Past that window there are no frames left to count, so availability falls back
to counting the frames in the **built video**, and says so.

Treat those days as a floor, not a fact: the daily video leaves out event-burst
frames when `daily_video.include_events` is off, so a stormy day will read
lower than it actually was. Days with neither frames nor a video report nothing
rather than 0%.

### Night-mode cameras

A night camera's folder spans noon-to-noon so one night lands in one file, which
means its scheduled window crosses midnight. Leading and trailing gap detection
is skipped for those cameras rather than reporting times that would be wrong —
coverage and between-frame gaps still report normally.

### Why frames were missed

A failed snapshot is recorded to `data/capture_misses.jsonl` with a reason:

| Reason | Means |
|---|---|
| `unreachable` | the camera refused the connection or could not be resolved — power, network, or a wrong host |
| `timeout` | the camera accepted the connection but did not answer in time |
| `bad_response` | HTTP 200 that was not a JPEG — usually bad credentials, which Reolink returns as a JSON error body |
| `http_error` | the camera returned an HTTP error status |
| `write_failed` | the frame arrived but could not be written to disk — nearly always a full disk |
| `wrong_size` | the camera answered with a picture of another size than its main stream (see below); the frame is kept in `offsize/` and is not in the video |
| `error` | anything else |

The distinction between `unreachable` and `write_failed` is the point. Both
produce a missing frame, and treating them alike turns "the disk is full" into
"all three cameras went offline at once", which sends you looking in entirely
the wrong place. Camera passwords are stripped from the recorded detail, the
same way they are from the log.

On a completely full disk this log can't be added to either. Capture then
records the reason in `capture_status.json` instead, and Home shows those
cameras as **Can't save**; see
[Low-space warnings](Storage-and-Performance#low-space-warnings-and-keeping-the-figures-honest).

This log only covers failures since the feature existed. Coverage percentages
and gaps do not depend on it, so older days still report — just without a
reason attached.

### Snapshots of the wrong size

A Reolink device normally answers a snapshot request at its main-stream
resolution, but now and then it returns a small sub-stream picture instead. One
such frame in a day's sequence used to cost the daily video most of its frames
([#73](https://github.com/SeriesOfTubez/reolapse/issues/73)). So capture asks
each camera for its main-stream size when it starts, and again after you save
config changes, and checks every snapshot against it. A frame of another size is
retried once; if it is still wrong it is saved in the day's **`offsize/`**
subfolder (kept, never built into a video, pruned with the day) and counted as a
missed frame with the reason `wrong_size`. If someone changed the resolution in
the camera's own settings, the snapshot matches the camera's new setting and the
check follows it. Turn it off with `capture.resolution_check: false`.

Builds are also safe against odd frames that got in some other way: see
`daily_video.max_mismatched_frames` and `yearly.mismatched_resolution` in the
[Configuration Reference](Configuration-Reference).

## Pausing a camera

Each camera on today's card has a **Pause** / **Resume** toggle (it needs the Config-page
passcode when one is set). A paused camera takes no frames and records no capture problem.
The paused time is not counted as expected, so it does not lower the percentage or show up as a gap.
A pause lasts at most `control.pause_max_hours` (default 24, `0` = until you resume it). The same
switch is available from Home Assistant when MQTT commands are on.

## Building or rebuilding a day

The **Build** control in the page header takes a date and, optionally, a single
camera. Each past day's card also has a quiet **Build** link for that day (none on
today's, which isn't over yet). Daily videos in the player get a **Rebuild**
button too, which re-encodes that day for that camera.

Useful when:

- a nightly build failed and the day never got a video;
- a day's video is truncated or corrupt and you want it re-encoded from the
  frames;
- you changed `daily_video` settings (`max_height`, `crf`, `preset`, `fps`) and
  want to see them applied to a day you already have.

Things worth knowing:

- **Only works while the source frames survive.** Past
  `storage.keep_snapshots_days`, a day's frames are gone and it cannot be
  rebuilt — which is also why pruning now refuses to delete frames sitting
  behind an unreadable or implausibly short video.
- **Builds are queued.** Build and Rebuild add a request to a queue, and a
  build runner (`reolapse-build.service` on systemd, the scheduler container on
  Docker) runs them one at a time. The header shows "Queued" until the build
  starts, and asking for the same build twice queues it once. One at a time
  matters: two encodes at once on a small host is how a slow build becomes a
  swapping one (see [Storage & Performance](Storage-and-Performance)), and they
  would fight over the same output paths. Why the web page no longer builds
  itself is in [Hardware encoding](Storage-and-Performance#hardware-encoding-vaapi).
- **It runs in the background.** Builds often take an hour or more. Progress
  shows in the header indicator, with the camera position and the encoded-frame
  percentage.
- **The existing video is only replaced once the new encode is verified.** A
  failed or truncated rebuild leaves the old file untouched.
- **Gated by the Config-page passcode** when one is set — see
  [Security](Security).
- **Yearly videos have a rebuild button too**, which re-renders that camera's
  year from the frame archive. That archive is never pruned, so a yearly video
  is always rebuildable, and the minimum-days threshold
  (`yearly.min_days_before_render`) is skipped for a build you ask for by hand.
  Empty or unreadable frames in the archive are skipped with a warning rather
  than failing the build.
- Event videos have no rebuild button, because they are built per tag span by
  a different subcommand (`build_timelapse.py events`).
