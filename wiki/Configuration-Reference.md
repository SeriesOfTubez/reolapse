# Configuration Reference

## Configuration

Everything lives in `config/config.yaml` (copy from `config.example.yaml`). Secrets do
not: reference them as `${VAR}` and put the values in `.env`. Highlights:

| Key | Meaning |
|---|---|
| `cameras[].host` / `channel` | Camera IP + `0`, or NVR IP + channel number |
| `cameras[].ptz_home` | Quarantine frames taken off a PTZ camera's home position |
| `cameras[].daylight_window` | Per-camera day/night schedule; each key falls back to `capture.daylight_window` — see [Per-camera schedules](PTZ-and-Night-Capture#per-camera-schedules) |
| `cameras[].interval_seconds` | Per-camera capture cadence; falls back to `capture.interval_seconds` |
| `cameras[].events_enabled` | `false` makes a camera ignore events entirely — no burst capture, no event clips (default `true`) — see [Cameras that sit out events](PTZ-and-Night-Capture#cameras-that-sit-out-events) |
| `cameras[].include_events_in_daily` | Per-camera override of `daily_video.include_events`; omit the key to follow the global setting |
| `capture.timezone` | IANA timezone for capture timing/day boundaries; blank auto-detects from location, else falls back to the host clock |
| `capture.interval_seconds` | Base capture cadence (default 60, minimum 10) |
| `capture.resolution_check` | `true` (default): ask each camera what its main stream is set to (`GetEnc`) and keep a snapshot of any other size in the day's `offsize/` folder; see [Snapshots of the wrong size](Camera-Availability#snapshots-of-the-wrong-size). Works for a camera connected directly and for an NVR channel. `false` = no check. A camera that cannot be asked is not checked |
| `capture.start_time`/`end_time` | Optional fixed daily capture window |
| `capture.daylight_window` | Capture only around actual sunrise/sunset instead of a fixed clock window — see [Night capture & IR cameras](PTZ-and-Night-Capture#night-capture--ir-cameras) |
| `storage.keep_snapshots_days` | Retention for raw frames after their video builds |
| `storage.stale_build_cleanup_hours` | Each build deletes working folders and half-written videos left by a killed build once they're older than this (default `24`; `0` = off). Never runs while another build is running. |
| `storage.build_lock_wait_minutes` | Only one build runs at a time (a `build.lock` file in the storage root). Automatic builds (the daily and yearly timers, the Docker scheduler, night-mode builds) wait up to this many minutes for a running build to finish before giving up (default `360`, whole minutes, `1`-`1440`). |
| `storage.build_history_days` | How long the build history (Home's Latest builds and Build nights, failed-build cards in Videos) is kept (default `90`, 7-3650). Applies at the next build. On the Config page (Storage & retention) |
| `storage.sprite_detail` | Hover-preview detail: `fast` (default, keyframes only) or `exact` (every frame, much slower). Applies to videos built from now on; Config has "Redo previews now" and "Redo tonight" — see [Thumbnails](Storage-and-Performance#thumbnails) |
| `control.manual_event_default_minutes` / `manual_event_max_minutes` | Length of an **on-demand event** when none is given (default `30`) and the longest one allowed (default `240`, 1-1440); longer requests, from the web page or MQTT, are shortened to it. The default cannot exceed the maximum |
| `control.manual_event_max_active` | On-demand events running at once (default `5`); a camera can be in only one event at a time |
| `control.manual_event_overrides_opt_out` | A camera you pick by name for an on-demand event takes part even if its `events_enabled` is `false` (default `true`). "All cameras" never includes such a camera. `false` skips it |
| `control.manual_event_clip` | Build a `manual` clip for each on-demand event with the On-demand tag (default `true`; an event with a weather tag always gets a clip). Events less than the merge gap apart become one clip. Their frames are left out of that day's daily video, so `false` puts them back in it |
| `control.pause_max_hours` | A paused camera resumes by itself after this long (default `24`; `0` = never) |
| `mqtt.commands_enabled` | Let Home Assistant start/stop on-demand events, pause cameras and start today's build over MQTT (default `false`). See [Commands](Home-Assistant#commands-optional) and [Security](Security#mqtt-commands) |
| `mqtt.command_rate_per_minute` | Command messages handled per minute; the rest are dropped (default `20`, 1-600) |
| `daily_video.deflicker_size` | Deflicker window; `0` disables |
| `daily_video.max_height` | Downscale sources taller than this (px); `0` = original resolution. Also applies to yearly and event videos |
| `daily_video.max_bitrate_mbps` | Bitrate cap in Mbps (default `30`); `0` = uncapped. Also applies to yearly and event videos. Set together with `max_height` by the Config page's **Video quality** slider: Compact (720p, 8), Balanced (1080p, 20), High (1440p, 30), Original (full resolution, uncapped) |
| `daily_video.retention_days` | Delete a daily video this many days after its date; `0` = forever |
| `daily_video.retry_attempts` / `retry_per_night` | Retries of a missed daily video (frames on disk, no video): at most this many tries per day (default `3`, 1-10) and this many days per night (default `1`, 1-10) — see [Missed daily videos](Storage-and-Performance#missed-daily-videos) |
| `daily_video.encoder` | `auto` (default): the GPU (VAAPI, Intel) when a test encode works, else libx264; `software`: libx264 always. Also applies to yearly and event videos. **Encode preset** applies to software only; the GPU uses **Quality (CRF)** as its quality target. See [Hardware encoding](Storage-and-Performance#hardware-encoding-vaapi) |
| `daily_video.vaapi_device` | The render node `auto` tries (default `/dev/dri/renderD128`); must be one node under `/dev/dri/` |
| `daily_video.max_mismatched_frames` | A day's frames normally share one size. When some differ (a camera briefly sent its sub-stream picture), up to this many are **skipped**; more than this are **resized** to the day's usual size. Whole number, `0`-`100000`, default `360` (about an hour at 10 s); `0` = always resize. Applies to daily videos and event clips |
| `daily_video.include_events` | Weave storm/snow **burst** frames into the daily video (default `false`) — see [Event frames in the daily video](Weather-and-Storm-Detection#event-frames-in-the-daily-video) |
| `yearly.min_days_before_render` | Wait until this many days are archived before rendering the yearly video (default 30); `0` renders as soon as any frames exist, `yearly --force` overrides once |
| `yearly.video_frames_per_day` / `video_window` | Pacing of the yearly video |
| `yearly.mismatched_resolution` | Archived frames whose size differs from the year's usual one: `resize` (default; the archive is permanent, nothing is silently dropped) or `drop` (left out, with a warning) |
| `yearly.retention_years` | Delete a yearly video once it's this many years old; `0` = forever. Cheap to set low — see [Storage estimates](Storage-and-Performance#storage-estimates) |
| `events.weather_enabled` | Storm/snow/rain tagging + burst capture (needs `events.zip` or `latitude`/`longitude`) |
| `events.lunar_enabled` | Moon-event tagging — no location required |
| `events.season_enabled` | Spring/summer/fall/winter tagging on frames + video metadata — no location required |
| `events.storm_cape_min` / `storm_precip_mm` | Live storm-detection thresholds — see [Weather & Storm Detection](Weather-and-Storm-Detection). Config page: **Storm detection tuning** slider |
| `events.wind_gust_kmh` | Gusts at or above this tag `wind` (default `60` km/h) — see [Wind](Weather-and-Storm-Detection#wind). Config page: **Wind detection tuning** slider. **Legacy:** `events.storm_gust_kmh` (when gusts tagged `storm`) is still read when this key is absent; the Config page renames it on the next save, and a config that still has it records `wind` wherever it lists `storm` |
| `events.snow_cm_min` | Live snow-detection threshold, cm in the reporting interval (default `0.0`) — **not** the same unit as `forecast_snow_cm_min` below. Config page: **Snow detection tuning** slider — see [Weather & Storm Detection](Weather-and-Storm-Detection#how-snow-is-detected) |
| `events.burst_tags` | Tags that switch capture to the burst interval (default `storm`, `wind`, `snow`) |
| `events_video.tags` | Which tags get their own `<date>_<tag>.mp4` clip (default `storm`, `wind`, `snow`; any tag works, including moon events) |
| `events_video.min_seconds` | Floor a clip gets padded up to (default `5`); every tagged span gets a clip, but one shorter than this is padded with extra frames from around the event rather than skipped. Converted to a frame count via `events_video.fps`. Pre-0.4 configs' `min_frames` is still honored if `min_seconds` is absent — see [Weather & Storm Detection](Weather-and-Storm-Detection) |
| `events_video.max_seconds` / `max_seconds_by_tag` | Optional ceiling on a weather-event clip, in seconds at `events_video.fps` (default `0` = off; otherwise `0` or at least `min_seconds`). A longer event's clip uses evenly spaced frames from the whole event, so it plays faster and is smaller; the skipped frames are deleted with the snapshots after `storage.keep_snapshots_days`. Per-tag override (YAML only; `0` turns it off for that tag). On-demand events are not capped here, and clips already built are never changed |
| `events_video.gap_minutes` / `gap_minutes_by_tag` | Minutes of quiet that still count as one event (default `20`); optional per-tag override. Shared with the daily video's event-frame exclusion filter, so both agree on where one event ends and the next begins |
| `events_video.deflicker_size` / `deflicker_by_tag` | Deflicker for event clips — off by default (protects lightning in storm clips), overridable per tag (e.g. enable for `snow`) |
| `events_video.retention_days` | Delete an event clip this many days after its date; `0` = forever |
| `mqtt.*` | Optional, off by default: publish status to Home Assistant over MQTT (`enabled`, `host`, `port`, `username`, `password` as a `${VAR}`, `tls`, `tls_ca`, `node_id`, `discovery_prefix`, `base_url`, `publish_interval_seconds`). Read-only; runs in the capture service, which applies changes within a few seconds (reconnecting to the broker) — see [Home Assistant (MQTT)](Home-Assistant) |
| `webapp.accent_color` | UI accent color: `indigo` (default), `rose`, `tangerine`, `lime`, `teal`, `blue`, `violet`, `orchid`, `graphite` (neutral grey). Old names are still accepted and shown as the nearest new colour: `amber`/`red` → `tangerine`, `yellow` → `lime`, `green` → `teal`, `purple` → `violet` |
| `webapp.workers` / `webapp.threads` | Gunicorn worker processes (default `2`, 1-16) and threads per worker (default `8`, 1-64). Restart the web service to apply. On the Config page (Web UI section) |
| `webapp.session_hours` | How long a login lasts (default `12`, 1-720). Applies to new logins. On the Config page (Web UI section) |
| `webapp.login_max_failures` / `webapp.login_window_seconds` | The login lockout: this many failed attempts (default `10`, 1-100) within this many seconds (default `300`, 30-86400) lock the login out until the window passes. Applies immediately. The lockout can't be turned off. On the Config page (Web UI section) |
| `webapp.attention_offline_intervals` | Home banner: a camera is offline after this many missed capture intervals while it should be capturing (default `3`, 1-100). Applies now |
| `webapp.attention_gap_minutes` | Home banner: flag a capture gap today of at least this many minutes (default `30`, 5-1440). Applies now |
| `webapp.attention_disk_pct` / `attention_disk_warn_pct` | Home: disk-full banner at this percentage used (default `90`, 51-99); the Disk tile turns to a warning at the second (default `80`, 50-98, must be lower). Applies now |
| `webapp.attention_disk_full_mb` | Home: free space at or below this many MB counts as a full disk, so cameras that can't save read "Can't save" instead of "Offline" (default `500`, 50-50000). Applies now |
| `webapp.attention_heavy_day_pct` | Home and the header banner: warn when the free space is below this percentage of what the heaviest of the last 14 complete days added (default `100`, 0-500; `0` turns it off). Applies now |
| `webapp.whats_new_days` | After an upgrade, the header shows a "What's new" banner for this many days (default `14`, 0-365; `0` never shows it). Applies now |

See the inline comments in `config.example.yaml` for the full reference.

## Config page & network discovery

The **Config** tab edits `config/config.yaml` from the browser instead of by hand:
every setting above except secrets (see below) is exposed as a checkbox,
dropdown, radio, or text field.

<p align="center">
  <img src="https://raw.githubusercontent.com/SeriesOfTubez/reolapse/main/assets/screenshot-config.png" width="820" alt="ReoLapse Config page, Cameras section: name, host, channel, username, a password dropdown of .env variable references, and HTTPS / verify-SSL toggles, with Save and Restart services buttons">
</p>

- **Passwords are always a variable reference, never a real value, in the
  UI.** Each camera's password field is a dropdown of `REOLINK_PASSWORD*`
  variables this server has loaded from `.env` (names only — the actual
  values never reach the browser); pick one, or choose "Custom" to reference
  a variable you haven't added to `.env` yet. The save endpoint independently
  rejects anything that isn't a `${VAR}` reference, so a literal password
  typed into the form can't end up in `config/config.yaml` even if the UI is
  bypassed.
- **Fields the UI doesn't have a control for are preserved as-is.** The page
  edits the config it fetched in place rather than rebuilding it from
  scratch, so things like a camera's `ptz_home` block or
  `events_video.deflicker_by_tag` survive a save untouched even though
  there's no form control for them yet.
- **Most changes apply without a restart.** The web app re-reads
  `config/config.yaml` as soon as it changes, and the Config page switches the
  accent color the moment you save. Capture checks the file every few seconds and switches to a saved
  change by itself, keeping pending night builds and any active burst; a
  config it can't load or validate is logged and the previous one stays in
  force. Every video build reads the config when it starts, so encode,
  yearly, event-clip and retention settings apply from the next build. Only
  two kinds of setting still need a restart: `storage.root` (capture keeps the
  old location until `upgrade.sh` has been re-run and capture restarted) and
  `webapp.host`, `port`, `workers` and `threads` (the web server binds them at
  start).
- **Each field says when it applies.** Settings that apply at once carry no
  note. A field tagged **Next build** changes how videos are built (encoding,
  yearly and event-clip settings, retention, build waits), so it applies the
  next time a video is built; rebuild a video to apply it to one that already
  exists. A field tagged **Web restart** or **Capture restart** is one of the
  settings above that need a restart. After a save, the line next to Save says
  what happened: "capture applied it at 14:02:07" once the capture service has
  loaded the change, "applies at the next build" for build-only changes, and
  which service needs a restart, if any. The **Restart services** button turns
  yellow only while one is waiting.
- **Restart services button.** On a systemd deployment, the Config page's
  footer has a **Restart services** button that runs
  `systemctl restart reolapse-capture.service` and
  `reolapse-web.service` for you, so you don't need shell access just to
  apply a config change. It needs no sudo: the web service writes a trigger
  file under `/run/reolapse/` and a systemd path unit
  (`reolapse-restart.path`, installed by `install.sh`/`upgrade.sh`) performs the
  restart as root — see the [Security](Security) page. Without that unit the
  button fails with a clear error instead of hanging. After the page reloads it
  reports when capture came back up ("Capture restarted at …"), or warns if its
  start time didn't change. Docker
  deployments don't have `systemctl` at all — the button detects this and
  tells you to run `docker compose restart` instead. The page waits for the
  web service to start answering again and then reloads itself, so there's
  nothing to refresh by hand; if it hasn't come back within 45 seconds the
  page says so and points you at `systemctl status reolapse-web`.
- **When it can't save.** The page says up front when the config can't be saved
  from the browser, and why (for example, the web service can't write the config
  directory). A failed save says what went wrong instead of a generic error. On
  systemd the web service may write the whole `config/` directory, so replacing
  `config.yaml` with an editor, `sed -i` or `mv` no longer breaks Save; in 0.7.0
  it then failed with "Read-only file system".
- **Comments are not preserved.** This editor round-trips the YAML as data,
  not text, so saving from the UI strips out `config/config.yaml`'s hand-written
  comments. A backup of the previous file is written to `config/config.yaml.bak`
  before every save. If you change `storage.root`, the save note reminds you to
  re-run `upgrade.sh` on systemd installs — the service sandbox only allows the
  storage path it was set up with.
- **Config page access (optional passcode).** The **Config page access**
  section at the bottom of the page lets you set a single passcode that gates
  this page and its write/scan endpoints — video browsing stays open. Setting
  the first passcode is allowed from the open page (it logs you straight in);
  changing or removing it afterward requires being logged in. See
  [Security](Security) for how it's stored and what it does and doesn't
  protect. Setting or changing the passcode also rewrites `config/config.yaml` (same
  `.bak` backup, same comment-stripping caveat as above).
- **Network discovery** (inside the Cameras section) scans your `/24` for
  Reolink devices and lists the ones it finds. An unauthenticated probe can
  only confirm a device is there, not what it is — click **Identify & add**
  on a result, supply credentials, and it fetches the real model/name/channel
  list before adding anything. The credentials you type there are used for
  that one lookup only and are never saved; you still need to add the real
  password to `.env` yourself before restarting capture. If a scan seems to
  miss a device, try it again — the first scan after a service restart can
  occasionally undercount on constrained hardware (observed on a 1-vCPU
  reference VM; consistently found everything on immediate re-runs).
  Discovery only sees whatever network the server itself is on — inside
  Docker's default bridge network, that's the container's private subnet,
  not your LAN; run outside Docker or add `network_mode: host` if you want
  discovery to work in a container.
