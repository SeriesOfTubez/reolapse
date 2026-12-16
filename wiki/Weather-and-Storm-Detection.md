# Weather & Storm Detection

`events.weather_enabled` and `events.lunar_enabled` are independent
switches — turn on either, both, or neither.

With `events.weather_enabled: true` and a location set (`events.zip`, or
`latitude`/`longitude`), capture polls NWS + Open-Meteo every `poll_minutes`
for storm/snow/rain conditions. Active tags are appended to
`data/conditions/<date>.jsonl` and embedded in each frame as a JPEG comment
(`{"tags":["storm"]}`, visible in exiftool). Storms/snow trigger burst
capture, and the nightly build renders a clip per event span into the
**Videos** gallery (filter: Events). Deflicker for these clips is off by default (it would smooth
away lightning flashes) but is fully configurable — see
`events_video.deflicker_size` / `deflicker_by_tag` in the
[Configuration Reference](Configuration-Reference) if you'd like it on for snow,
which has no lightning to protect. If weather tagging is enabled without a
resolvable location, storm/snow tagging is skipped and the web UI shows a
warning banner.

## Event frames in the daily video

While a storm or snow burst is active, capture drops to
`events.burst_interval_seconds`, and those minutes land in the same
`data/snapshots/<camera>/<date>/` folder as everything else — so a storm hour
is far denser than the rest of the day, and the daily video crawls through it
at a fraction of its normal pace.

`daily_video.include_events` (default `false`) excludes frames captured
inside an active burst span from the daily `.mp4` **only**. The event clip on
the Videos view's Events filter, the yearly video's frame archive, and the frames on disk are
all untouched — this setting affects nothing but which frames make it into
that one video. Exclusion is driven by `events.burst_tags` specifically (not
`events_video.tags`, which is a separate, independent list of what gets its
own clip and can legitimately include non-burst tags like moon phases), and
spans are reconstructed from `data/conditions/<date>.jsonl` with the same,
configurable gap merge (`events_video.gap_minutes`) the event clips use — so
a frame is excluded from the daily video exactly when it's inside the span
that produced an event clip, never more or less. It's skipped entirely for
`events_enabled: false`
cameras: they never burst, so during a site-wide storm their frames are
ordinary cadence frames, and excluding them would gouge a hole in an
unaffected camera's day.

Any camera can override the global setting with `include_events_in_daily` —
see the [Configuration Reference](Configuration-Reference). If a day ends up
almost entirely inside a burst span, the daily video for that day is skipped
rather than rendered nearly empty (the yearly archive still gets that day's
frames regardless). Changed your mind after the fact? Rebuild it with
`build_timelapse.py daily --date YYYY-MM-DD --camera X` — that only works
while the day's snapshot frames still exist, i.e. within
`storage.keep_snapshots_days`.

## How a storm is detected

Weather services report "thunderstorm" far less often than thunderstorms
happen. Open-Meteo's `weather_code` only returns the thunderstorm values
(WMO 95/96/99) in a minority of actual storms — a storm downpour normally comes
back as *rain showers* instead. Detecting storms from that code alone means the
`storm` tag almost never fires, so no burst capture and no event clips. A real
deployment ran 19 days through repeated storms and logged **zero** storm tags
for exactly this reason.

So `storm` is corroborated from independent signals, any one of which is
enough:

| signal | source | why |
|---|---|---|
| An active severe alert | NWS alerts (US) | officially warned events |
| Observed thunderstorm | nearest NWS station (US) | what's actually happening now, not a forecast |
| WMO code 95 / 96 / 99 | Open-Meteo | when the model does say thunderstorm |
| Rain **plus** high CAPE | Open-Meteo | convective rain the code labels as showers |

CAPE (convective available potential energy) is *potential*, not occurrence — it
can sit above 2000 J/kg under a clear sky — so it only ever tags a storm
alongside actual falling rain. Tune the thresholds with `events.storm_cape_min`
and `storm_precip_mm`, or from the Config page under **Storm detection
tuning**. Gusts are not part of this: see the next section.

## Wind

Windy days are their own event, `wind`, because they make fun cloud
timelapses even when nothing is falling from the sky. A `wind` tag fires when:

| signal | source |
|---|---|
| Gusts at or above `events.wind_gust_kmh` (default `60` km/h) | Open-Meteo |
| An active High Wind, Wind Advisory or Extreme Wind alert | NWS alerts (US) |
| An observed squall | nearest NWS station (US) |

A moment can carry both `storm` and `wind`. Tune the threshold from the Config
page under **Wind detection tuning** (Conservative 80 km/h, Balanced 60,
Aggressive 45) or by editing `wind_gust_kmh`. Like the other sliders it tunes
the Open-Meteo signal only; NWS alerts and observations are keyword matches.

Pick `wind` under **Burst tags** and **Event video clips** to record it, the
same way as `storm` and `snow`. Before wind existed, gusts tagged `storm`, so
the old key is `storm_gust_kmh`. It is still read when `wind_gust_kmh` is
absent, and a config that still has it and never mentions `wind` records
`wind` wherever it lists `storm`, so upgrading changes nothing you record. Open
the Config page and save once: it renames the key and writes `wind` into the
lists, after which the config says so explicitly.

Replaying history: frames tagged `storm` by gusts before the split keep that
tag in the conditions log, so old event clips are unchanged.

Replayed against 92 days of real hourly weather, this raised storm detection
from 5 days to 17, with 5 dry-hour triggers out of 1588 (all of them genuine
gust fronts).

## How snow is detected

| signal | source | why |
|---|---|---|
| An active severe alert | NWS alerts (US) | officially warned events (blizzard, winter storm, etc.) |
| Observed snow/sleet/ice pellets | nearest NWS station (US) | what's actually happening now, not a forecast |
| WMO code 71/73/75/77/85/86 | Open-Meteo | when the model reports a snow code |
| Any measurable snowfall | Open-Meteo | catches snow reported with no snow code — light or mixed precipitation |

The last row is gated by `events.snow_cm_min` (default `0.0`, cm in the
reporting interval — the same "in the interval" phrasing as
`storm_precip_mm`, and **not** the same unit as `forecast_snow_cm_min`, which
accumulates across a whole forecast day): the tag fires only once the
snowfall rate clears the threshold, unless the field is missing from
Open-Meteo's response entirely, in which case detection falls back to the
snow-code row above and ignores the threshold rather than reading a missing
value as "no snow." At the default `0.0` this is behavior-compatible with
just checking the code, plus catching measurable snowfall reported with no
code at all — the same class of gap the storm corroboration above closes.
NWS alerts and station observations are keyword matches and stay
unthresholded regardless of this setting, same as the storm alert/observed
rows above.

The storm, wind and snow thresholds are exposed on the Config page as
**Storm detection tuning** / **Wind detection tuning** / **Snow detection tuning** sliders with
Conservative / Balanced / Aggressive presets — dragging one writes concrete
numbers into the same config keys described here (no separate "preset"
setting is stored), and a hand-edited value that doesn't exactly match a
tier shows as "Custom." Each tier carries a one-line note in the UI describing
what it trades away, since the name and the raw numbers alone don't convey it:

| Tier | Storm | Wind | Snow |
|---|---|---|---|
| Conservative | only severe storms; few false alarms, but pop-up storms will be missed | 80 km/h: only strong gust fronts and squalls | only real accumulation; flurries ignored |
| Balanced | catches most real storms without tagging ordinary rain | 60 km/h: gusty days that move clouds and trees noticeably | any measurable snowfall in the reporting interval |
| Aggressive | catches weak and pop-up storms; expect some heavy showers tagged as storms | 45 km/h: breezy days too; expect more clips | any snow at all, including a reported trace |

Worth remembering when a storm you clearly remember doesn't appear in the
Videos view (Events filter): at **Balanced**, a thunderstorm that never reaches CAPE 800 J/kg or
a thunder code, with no NWS alert and the station reporting plain rain, is tagged
`rain` — and `rain` is in neither `events.burst_tags` nor `events_video.tags` by
default, so it produces no burst and no clip.

## Surviving API outages

These free services hand out timeouts and 502/503s fairly regularly. A failed
poll tells you nothing about the weather, so ReoLapse holds a source's last
known tags for `events.stale_grace_minutes` (default: three polls) instead of
reading the outage as *all clear*. Without this, one timed-out request in the
middle of a storm ends the burst early and truncates the event clip.

## On-demand events

Something interesting the weather feeds can't see? Home's **On-demand event** panel starts an
event for one camera or all of them, for a length you choose. The cameras are always
recording; an event gives the period its own clip. Capture notices within about 5 seconds and
runs at the Burst interval until the event ends or you press Stop. It works with weather, lunar and season tagging all switched off.

- **Tag.** The panel's Tag menu defaults to **On-demand** (the tag `manual`). To file the clip
  with the weather you are looking at, pick `storm`, `wind` or `snow`; these are offered when
  they are in `events_video.tags`, so the clip always gets built. The tag, and the cameras it
  applies to, are written to the conditions log, so a clip is built per camera and an event for
  one camera does not make a clip, or a burst, on the others. The clip is `<date>_<tag>.mp4`
  (`<date>_manual.mp4` for On-demand); events closer together than the merge gap become one clip.
- **Cameras with Events off.** A camera you pick by name takes part even if its **Events** setting
  is off (`control.manual_event_overrides_opt_out`, default on; turn it off to skip such cameras).
  "All cameras" still covers only the cameras that take part. An opted-out camera never gets
  weather bursts, weather tags or weather clips; it gets exactly the on-demand events that name it.
- **One event per camera.** A camera that is already in an event, an on-demand one or an
  automatic weather one that is running now, is refused: "front-yard is already in a storm
  event". "All cameras" starts on the free cameras and says which it left out.
- **A weather event during an on-demand one.** The on-demand event keeps running and keeps its
  clip. If an automatic event with a *different* tag begins on the same camera, its clip starts
  after the on-demand event ends (and there is none if it ended first), so no frame is in two
  clips. With the *same* tag the two become one continuous clip.
- Its frames are left out of that day's daily video like any event's. `control.manual_event_clip: false`
  stops the clips of On-demand events and puts their frames back in the daily video.
- Lengths are capped at `control.manual_event_max_minutes` (default 240), with at most
  `control.manual_event_max_active` events at once. Starting or stopping needs the Config-page
  passcode when one is set. Home Assistant can do the same over [MQTT](Home-Assistant#commands-optional) if you turn commands on.

## Long events: a maximum clip length

An all-day snow event at the 10-second burst interval is about 8,500 frames. Its
clip runs almost 5 minutes at 30 fps and can be a gigabyte per camera, on top of
that day's daily video. `events_video.max_seconds` caps how long a clip can be.
It is off (`0`) by default.

When it's set, a longer event's clip uses evenly spaced frames from the whole
event, so you still see all of it, just faster. With `max_seconds: 60` that snow
day becomes a 60-second clip of about 1,800 frames: the whole day at roughly 5×
speed and about a fifth of the size. Events shorter than the cap are unchanged.

- `max_seconds_by_tag` (YAML only) sets a different cap per tag, and `0` turns it
  off for that tag. The cap can't be shorter than `min_seconds`.
- On-demand events are never capped here. Their length is limited by
  `control.manual_event_max_minutes` instead.
- Only new clips are affected: the nightly build, or a Rebuild of a day whose
  frames are still on disk. Clips that are already built never change.
- The frames a capped clip skips are deleted with the day's snapshots after
  `storage.keep_snapshots_days`. With `daily_video.include_events` off (the
  default) burst frames aren't in the daily video either, so after that the clip
  is the only video of the event.

## The conditions log is the only record

Event clips are reconstructed from `data/conditions/<date>.jsonl` — not from
the tags embedded in the frames. If a day has no entry for a tag, no clip can
be built for it afterwards, even though the frames themselves are tagged
correctly. That makes the log worth protecting:

- A tag change is only marked as recorded **after** its line is written. It
  used to be marked first, so a failed write — a full disk — lost the change
  permanently: the next poll saw nothing new and never retried, and a storm
  could begin and end with nothing logged.
- A **failure while updating conditions can no longer take capture down**.
  Previously an out-of-space error while writing this log propagated out of the
  capture loop and killed the process; systemd restarted it, it re-detected the
  same change, and crashed again. Frames are worth more than tags, so the whole
  conditions refresh is now contained.
- A **half-written line is skipped** rather than raising. One truncated line —
  exactly what an interrupted append leaves behind — used to take out event
  building for that entire date.

If a day's log is missing or truncated anyway, its frames are still tagged and
still appear in the daily video; only the separate event *clip* is
unrecoverable.
