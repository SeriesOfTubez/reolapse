# Changelog

All notable changes to ReoLapse are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims
to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.8.0] - 2026-12-15

### Upgrade notes
- The config moved to `config/config.yaml`, so the Config page can keep saving when the file is replaced on disk, without the web service getting write access to anything else. systemd moves it for you. On Docker, move the file yourself and change the mount to `./config:/app/config:ro`. See [Upgrading](https://github.com/SeriesOfTubez/reolapse/wiki/Installation#upgrading).
- GPU encoding is on by default when an Intel GPU works (`daily_video.encoder`). On Docker the scheduler only gets the GPU with `docker-compose.hwaccel.yml`. See [Hardware encoding](https://github.com/SeriesOfTubez/reolapse/wiki/Storage-and-Performance#hardware-encoding-vaapi).
- Builds are queued. The web page and capture now hand builds to a separate build service instead of running them, so the one service reachable from your network never touches the GPU. Rebuild shows "Queued" until the build starts. See [Building or rebuilding a day](https://github.com/SeriesOfTubez/reolapse/wiki/Camera-Availability#building-or-rebuilding-a-day).
- Weather-event clips can have a maximum length (`events_video.max_seconds`). It's off by default; set it if all-day snow or storm clips take too much disk. See [Long events](https://github.com/SeriesOfTubez/reolapse/wiki/Weather-and-Storm-Detection#long-events-a-maximum-clip-length).
- Home reads the disk live. A camera that can't save because the disk is full shows "Can't save", not "Offline". New settings: `webapp.attention_disk_full_mb`, `webapp.attention_heavy_day_pct`. See [Low-space warnings](https://github.com/SeriesOfTubez/reolapse/wiki/Storage-and-Performance#low-space-warnings-and-keeping-the-figures-honest).
- Only if you ran the `0.8.0-rc.1` test image: the Home Assistant **Record event now** button is now **Start on-demand event** (`start_event`), and ReoLapse removes the old button by itself. See [Commands](https://github.com/SeriesOfTubez/reolapse/wiki/Home-Assistant#commands-optional).

### Added
- **GPU video encoding (VAAPI).** `daily_video.encoder: auto` (default) encodes daily, yearly and event videos on an Intel GPU when a test encode works, and in software otherwise. In testing it was about 6 times faster, with slightly lower quality at the same size. A hardware encode that fails is retried in software. `daily_video.vaapi_device` picks the render node, and Build nights shows which encoder ran. See [Hardware encoding](https://github.com/SeriesOfTubez/reolapse/wiki/Storage-and-Performance#hardware-encoding-vaapi).
- **Web and capture queue builds** (Rebuild, night-mode builds) instead of running them. This is what made GPU encoding safe to add: the web service is the one part of ReoLapse that listens on your network, and it now only writes a small, validated build request. It never runs ffmpeg and has no access to the GPU device. `reolapse-build.path` and `reolapse-build.service` (systemd) or the scheduler (Docker) run the builds, one at a time, and only they are given the GPU. The header shows "Queued" until the build starts. See [Building or rebuilding a day](https://github.com/SeriesOfTubez/reolapse/wiki/Camera-Availability#building-or-rebuilding-a-day).
- systemd: `install.sh` and `upgrade.sh` offer to install the Intel driver (`intel-media-va-driver`) and give the build services access to the GPU. `REOLAPSE_HW_ENCODE=yes|no` answers the prompt. See [systemd install](https://github.com/SeriesOfTubez/reolapse/wiki/Storage-and-Performance#systemd-install).
- Docker: the amd64 image includes Intel's VA driver, and `docker-compose.hwaccel.yml` gives the device to the scheduler. See [Docker](https://github.com/SeriesOfTubez/reolapse/wiki/Storage-and-Performance#docker).
- Capture checks each snapshot's size against the camera's main-stream setting (`capture.resolution_check`). A wrong-sized frame is kept in `offsize/`, left out of videos, and counted as a missed frame (`wrong_size`). See [Snapshots of the wrong size](https://github.com/SeriesOfTubez/reolapse/wiki/Camera-Availability#snapshots-of-the-wrong-size).
- Two settings for frames of another size that still reach a build: `daily_video.max_mismatched_frames` (skip up to this many, resize the rest) and `yearly.mismatched_resolution` (`resize` or `drop`). See the [Configuration Reference](https://github.com/SeriesOfTubez/reolapse/wiki/Configuration-Reference).
- **On-demand events.** Home has an On-demand event panel: pick a camera (or all), a tag, a length (5 to 120 minutes, or your own number) and an optional note, and capture runs at the Burst interval until it ends. The tag is On-demand (`manual`), or `storm`, `wind` or `snow` if you want the clip filed with the weather clips. Each event gets its own clip, and its frames stay out of that day's daily video like any other event's. A camera you pick by name takes part even with Events turned off (`control.manual_event_overrides_opt_out`, default on); "all cameras" still skips it. A camera is in one event at a time. If an automatic event with another tag starts during an on-demand one, its clip begins after the on-demand event ends. Works with weather, lunar and season tagging off. Needs the Config-page passcode when one is set. See [On-demand events](https://github.com/SeriesOfTubez/reolapse/wiki/Weather-and-Storm-Detection#on-demand-events).
- **Pause a camera.** Capture health has a Pause / Resume toggle per camera. A paused camera takes no frames and records no capture problems, and the paused time counts as neither missing frames nor downtime. It resumes by itself after `control.pause_max_hours` (default 24). See [Pausing a camera](https://github.com/SeriesOfTubez/reolapse/wiki/Camera-Availability#pausing-a-camera).
- **Home Assistant commands (off by default).** With `mqtt.commands_enabled: true`, Home Assistant can start and stop on-demand events (with an optional `tag`), pause or resume a camera, and start today's build. It gets a pause switch per camera, Start, Stop and Build buttons, and an "On-demand event active" sensor. Every command is validated and rate limited and retained messages are ignored, but the broker's logins and ACLs are the real protection. See [Commands](https://github.com/SeriesOfTubez/reolapse/wiki/Home-Assistant#commands-optional) and [MQTT commands security](https://github.com/SeriesOfTubez/reolapse/wiki/Security#mqtt-commands).
- New `control:` settings on the Config page under Events: default and longest event length, events at once, clip on/off, and the pause limit. See the [Configuration Reference](https://github.com/SeriesOfTubez/reolapse/wiki/Configuration-Reference).
- `test-camera` (`camera_check.py`) checks what a camera answers to (snapshot URLs, ONVIF, RTSP) and prints a pass/fail report with passwords and the host masked. There's a camera report issue form to paste it into. Capture still works with Reolink devices only. See [Camera Compatibility](https://github.com/SeriesOfTubez/reolapse/wiki/Camera-Compatibility).
- **Optional maximum length for weather-event clips** (`events_video.max_seconds`, off by default; `max_seconds_by_tag` per tag in YAML). A longer event's clip uses evenly spaced frames from the whole event. For example, an all-day snow event that would make a clip of almost 5 minutes (about 1 GB) can be held to 60 seconds: the whole day plays about 5 times faster, and the file is about a fifth of the size. On-demand events are not capped, and clips that are already built never change. See [Long events](https://github.com/SeriesOfTubez/reolapse/wiki/Weather-and-Storm-Detection#long-events-a-maximum-clip-length).
- `webapp.attention_disk_full_mb` (free space that counts as a full disk, default 500 MB) and `webapp.attention_heavy_day_pct` (warn when free space is below this share of the heaviest recent day's growth; 0 turns it off), on the Config page under Home dashboard. See [Low-space warnings](https://github.com/SeriesOfTubez/reolapse/wiki/Storage-and-Performance#low-space-warnings-and-keeping-the-figures-honest).
- **"What's new" banner after an upgrade.** For 14 days after an upgrade (`webapp.whats_new_days`, 0 turns it off) the header shows "Updated to X" with that release's Upgrade notes. Dismiss it and it stays gone in that browser for that version. A fresh install shows nothing. An install that already has data, like one coming from 0.7.0, shows "Updated to 0.8.0" without saying what from. `CHANGELOG.md` is now in the Docker image. See [Upgrading](https://github.com/SeriesOfTubez/reolapse/wiki/Installation#upgrading).

### Changed
- **The config now lives in its own directory, `config/config.yaml`** (with `config.yaml.bak` beside it). Why: on systemd the web service's sandbox allowed writes to that one file, and replacing the file (an editor, `sed -i`, `mv`) cut that permission off, so Save failed with "Read-only file system". A directory keeps the permission across a replace. The web service still can't create new files there or write anywhere else, and the code stays read-only to it. Docker's directory mount fixes the same problem there. A relative `storage.root` now resolves against the install directory (`/opt/reolapse`, or `/app` in Docker), so `./data` still means the same place. That only matters if you run with `--config` pointing somewhere else. See [Upgrading](https://github.com/SeriesOfTubez/reolapse/wiki/Installation#upgrading).
  - systemd: `upgrade.sh` moves `config.yaml` (and `.bak`) into `/opt/reolapse/config/`, so edit it there from now on. If both the old and the new file exist, the new one is used and the old one is ignored with a warning.
  - Docker: `mkdir config && mv config.yaml config/`, then change the compose volume to `./config:/app/config:ro`. The old single-file mount still works. See [Installation: Docker](https://github.com/SeriesOfTubez/reolapse/wiki/Installation#docker).
- The Config page says up front when the config can't be saved from there, and why. A failed save now gives the reason instead of a generic message. See [Config page](https://github.com/SeriesOfTubez/reolapse/wiki/Configuration-Reference#config-page--network-discovery).

### Fixed
- **Home is accurate when the disk fills.** On 2026-12-14 a full disk made Home say every camera was offline, with a stale disk figure and "Captured today 100%". Now:
  - The Disk tile and header banner read the disk live instead of using the last build's numbers.
  - A camera that can't save shows "Can't save", and Home shows one "The disk is full" line instead of a line per camera. Capture records why in `capture_status.json`, a file it overwrites in place so a full disk can't stop the write.
  - "Captured today" counts the scheduled frames that were covered, not files, so a morning of burst frames no longer hides an afternoon with nothing. See [Burst frames](https://github.com/SeriesOfTubez/reolapse/wiki/Camera-Availability#burst-frames-dont-inflate-the-percentage).
  - A heavy-day check warns when one snow or storm day could fill the disk. See [Low-space warnings](https://github.com/SeriesOfTubez/reolapse/wiki/Storage-and-Performance#low-space-warnings-and-keeping-the-figures-honest).
  - Durations say "1 day", not "1 days".
- Config page Save failed with "Read-only file system" after `config.yaml` was replaced on disk (by an editor, `sed -i` or `mv`). The web service now gets the whole config directory instead of one file. Errors no longer end with a stray "null". See [Config page](https://github.com/SeriesOfTubez/reolapse/wiki/Configuration-Reference#config-page--network-discovery).
- **Rebuilding one camera no longer hides the other cameras' event clips.** A build for one camera (Rebuild, a Home Assistant build for one camera, or a daily retry) dropped every camera's event entries for that date from the Videos gallery. The clip files stayed on disk and came back at the next all-camera build. Only the rebuilt camera's entries are replaced now.
- A daily build no longer fails when a few snapshots have another resolution, such as an NVR returning a sub-stream image ([#73](https://github.com/SeriesOfTubez/reolapse/issues/73)). Odd frames are skipped or resized before ffmpeg reads them. Thanks to @mikeyerke for the first fix ([#74](https://github.com/SeriesOfTubez/reolapse/pull/74)). Event clips skip unreadable frames too. See [Snapshots of the wrong size](https://github.com/SeriesOfTubez/reolapse/wiki/Camera-Availability#snapshots-of-the-wrong-size).
- `install.sh` and `upgrade.sh` pick only release tags (`vX.Y.Z`) as the latest release, so a pre-release tag can't be installed by mistake.
- The storage forecast could report a shortage that wasn't there, and the header then said storage "runs out in about 1 day". It spread event clips over the few days of snapshot folders on disk instead of the whole time ReoLapse has been recording, so clips looked about 10 times faster-growing. Now event clips are spread over the real history, and snapshots use the measured size of complete days, storm bursts included. A real shortage says when the disk would fill (as does the Home Assistant "Disk runway" sensor) instead of reporting 0 days. See [Retention & the storage forecast](https://github.com/SeriesOfTubez/reolapse/wiki/Storage-and-Performance#retention--the-storage-forecast).

## [0.7.0] - 2026-12-07

New Home page and Videos gallery, Home Assistant over MQTT, Gunicorn, and a sandboxed service user.

### Upgrading from 0.6.x
- Python 3.10 or newer is required (rules out Ubuntu 20.04 and Debian 11 system Python).
- **systemd: run `upgrade.sh` twice.** The first run still uses the old script. (`curl … | bash` needs one run, and so do later upgrades.)
  1. `cd /opt/reolapse` (or your install directory).
  2. `bash upgrade.sh`: updates the code. The services still run as your user.
  3. `bash upgrade.sh` again: creates the `reolapse` user, fixes file ownership and rewrites the units. A third run changes nothing.
- **Docker with your own compose file:** set the `web` service's command to `gunicorn -c webapp/gunicorn.conf.py`. Otherwise it keeps running Flask's development server.
- Change `storage.root` later? Re-run `upgrade.sh` so the sandbox allows the new path.
- The first nightly build makes video thumbnails and hover previews for existing videos: about 30 minutes per 300 videos on 2 cores.
- To downgrade to 0.6.x, hand the files back first: `sudo chown -R "$(id -un):$(id -gn)" /opt/reolapse/data /opt/reolapse/config.yaml* /opt/reolapse/.env`

### Added

#### Home page (new landing page)
- Attention banner when a camera is offline, today has a capture gap, the last build failed or the disk is nearly full. The thresholds are settings.
- Tiles: cameras online, frames captured today, disk, builds this week.
- A card per camera: latest frame, status, 14-day capture strip.
- Latest builds, Build nights (last 7 nightly builds: duration and result), forecast and storage.
- Refreshes every minute. Public, with no Rebuild or Delete.

#### Videos gallery (replaces Daily, Yearly and Events)
- Filter by type, camera, tag, month or year. Paged.
- Each card shows a thumbnail, length, size, and an event clip's tag and time.
- Hover a card to scrub through the video.
- Player: speed, Download, Rebuild, Delete, previous and next across pages, keyboard shortcuts.
- Filters and the open video are in the URL, so Back and shared links work.
- Videos built from now on show the clock time and storm, wind and snow spans while playing.

#### Home Assistant over MQTT (read-only, off by default)
- Per camera: last capture, capture problems, misses today, latest frame.
- Burst state, active conditions, build status, disk and runway, next forecast event, update status.
- Runs in the capture service. TLS always verifies the broker's certificate. See the Home Assistant wiki page.

#### Builds
- Missed daily videos (a build killed for lack of memory, a full disk) are retried at night: up to 3 tries per day, 1 day per night.
- A missed day past daily-video retention only gets its yearly frames archived, then its snapshots are pruned.
- Video thumbnails and hover previews for every video. Existing videos get them on the first night.
- Hover-preview detail: `fast` (default) or `exact`. Config has "Redo previews now" and "Redo tonight".

#### Forecast
- Wind is its own event (`wind`). `storm` now means thunder.
- A "Records" chip says what a forecast event would trigger and on which cameras.

#### New settings

| Setting | Default | Applies |
| --- | --- | --- |
| `webapp.workers`, `webapp.threads` | 2, 8 | web restart |
| `webapp.session_hours` | 12 | new logins |
| `webapp.login_max_failures`, `webapp.login_window_seconds` | 10, 300 | now |
| `webapp.attention_offline_intervals` | 3 | now |
| `webapp.attention_gap_minutes` | 30 | now |
| `webapp.attention_disk_pct`, `webapp.attention_disk_warn_pct` | 90, 80 | now |
| `events.wind_gust_kmh` | 60 | now |
| `daily_video.retry_attempts`, `daily_video.retry_per_night` | 3, 1 | next build |
| `storage.sprite_detail` | `fast` | next build |
| `storage.build_history_days` | 90 | next build |
| `storage.build_lock_wait_minutes` | 360 | next build |
| `storage.stale_build_cleanup_hours` | 24 | next build |
| `mqtt.*` | off | now |

### Changed
- The web app runs under Gunicorn (2 workers × 8 threads) instead of Flask's development server.
- Config changes apply without a restart: web workers and capture reload `config.yaml`. Still restart-only: `storage.root`, and the web host, port, workers and threads.
- Logins survive a restart (sessions are in SQLite).
- The Config page shows when each setting applies and what a save did.
- New UI: one header nav, in-page dialogs, and Cameras is now Capture health.
- Videos no longer autoplay.
- Forecast labels: "Thunderstorms" with the chance of rain, "Windy" with the peak gust.
- The 14-day availability report caches past days (it took 5–6 s).
- `events.storm_gust_kmh` still works. Opening the Config page renames it to `wind_gust_kmh`.

### Fixed
- Two builds could run at once. Now only one runs; the rest wait.
- A killed build left its working files behind (4.5 GB on one install). They are now cleaned up.
- Deleting a daily video kept its snapshots forever.
- `started_at` in the build status showed the last heartbeat.
- The build-failure dialog's log hint now names all three units.

### Security
- The services run as a no-login `reolapse` user in a systemd sandbox. Before, they ran as the installing user, often with passwordless sudo.
- Restart services no longer needs a sudoers rule; a root-owned path unit does the restart.
- API responses no longer contain exception text or server paths.
- Camera passwords no longer leak: Identify's error response, the capture log (URL-encoded passwords) and the PTZ check log.
- The logs no longer show your ZIP or latitude/longitude.
- PyYAML 6.0.4 or newer: fixes a merge-key DoS reachable from the Config page.
- Container images are signed with cosign and carry provenance and SBOM attestations. A release image is never overwritten.
- CI pins every action and scanner, adds CodeQL and Hadolint, and tests on Python 3.10 and 3.12.

### API
- `GET /api/videos`: filters and paging (`type`, `camera`, `tag`, `when`, `page`, `per`). Without them it returns the full list as before. Adds `duration_s`, `built_at` and thumbnail URLs.
- `GET /api/builds`: build history, including `nights`.
- `GET /api/availability`: `latest` per camera and the `attention` thresholds.
- `GET /api/forecast`: `next_season` and `schedule`.
- `GET /api/cameras/<camera>/latest.jpg` (`?w=480` for a small copy).
- New dependencies: `gunicorn`, `paho-mqtt`.

## [0.6.0] - 2026-11-15

### Fixed
- **Videos from high-resolution cameras stuttered, skipped minutes, or stalled
  partway in the browser.** The frames and the encodes were fine; the bitrate
  wasn't. CRF alone put a 5120×1920 camera at 100–160 Mbps, more than the web
  UI can stream, so playback dropped frames (daily videos looked like they
  skipped minutes) or stopped (a yearly video looked like it ended early).
  Encodes are now capped at 30 Mbps by default.

### Added
- **Video quality slider** on the Config page: Compact (720p, 8 Mbps),
  Balanced (1080p, 20 Mbps), High (1440p, 30 Mbps, default) or Original (full
  resolution, uncapped). It sets `daily_video.max_height` and the new
  `daily_video.max_bitrate_mbps`, which apply to daily, yearly and event
  videos. Replaces the raw "Max height" field. Existing videos keep their old
  encode until rebuilt.
- **Dependabot** watches pip packages, GitHub Actions and the Docker base image
  weekly; Dependabot alerts, security updates, secret scanning and push
  protection are enabled on the repository.

### Changed
- Minimum dependency versions raised to current releases (requests 2.34.2,
  PyYAML 6.0.3, Flask 3.1.3, python-dotenv 1.2.4, skyfield 1.55,
  tzdata 2026.6).
- GitHub Actions updated to their current major versions (checkout v7,
  setup-python v7, docker/* actions), which run on Node 24.

### Security
- **The CI dependency scan was not scanning anything.** `trivy fs` only reads
  exact `==` pins from `requirements.txt`, and this project's are `>=`
  floors, so the step found zero packages and always passed. CI now installs
  the dependencies and scans what pip actually resolved, and fails if that
  finds no packages. (The container image scan did cover these packages, so
  shipped images were checked throughout.)
- Gitleaks and Trivy are pinned to exact versions in CI instead of tracking
  `latest`/`main`.

## [0.5.1] - 2026-10-12

### Fixed
- **Yearly videos stopped updating after the full-disk event.** The 0-byte
  snapshots that event left behind had already been copied into the permanent
  yearly frame archive, and since 0.5.0's truncated-encode check, a single one
  fails the whole yearly encode -- every week, for good, because archive
  frames are never pruned. Builds now skip empty / non-JPEG frames with a
  warning instead, both from the yearly archive and from a day's snapshots.
- **One camera's failed yearly build no longer skips every camera after it.**
  `yearly` is isolated per camera the way `daily` already was, and still exits
  non-zero naming the cameras that failed.
- Yearly frames are archived via a temp file and rename, so a copy that hits a
  full disk leaves nothing behind rather than a permanent 0-byte frame.

### Added
- **Rebuild button on yearly videos.** The player's rebuild button previously
  existed only for daily videos; yearly videos can now be re-rendered from the
  web UI (`POST /api/build` with `{"kind": "yearly", "year": N}`). Yearly
  builds also now report progress through the header build indicator.

## [0.5.0] - 2026-09-11

### Security
- **The container image now upgrades its base OS packages at build time,
  closing 7 HIGH-severity `libuuid` / util-linux CVEs.** The Dockerfile
  installed ffmpeg and tini but never upgraded what `python:3.12-alpine`
  already shipped, so patched versions of *pre-installed* packages were only
  picked up whenever that base image happened to be rebuilt upstream. Alpine
  had published fixes for all seven; the image was carrying them regardless.

  `libuuid` goes from **2.42.1-r0 to 2.42.3-r1**, which resolves:

  | CVE | Issue |
  |---|---|
  | [CVE-2026-53612](https://avd.aquasec.com/nvd/cve-2026-53612) | TOCTOU in `mount` when applying post-mount ownership/mode changes |
  | [CVE-2026-53613](https://avd.aquasec.com/nvd/cve-2026-53613) | TOCTOU in `mount` via ancestor directory swap |
  | [CVE-2026-53614](https://avd.aquasec.com/nvd/cve-2026-53614) | SUID `mount(8)` allows `nosuid`/`noexec` bypass via `LIBMOUNT_FORCE_MOUNT2` |
  | [CVE-2026-76642](https://avd.aquasec.com/nvd/cve-2026-76642) | A failed external mount helper still runs privileged X-mount post-hooks |
  | [CVE-2026-78408](https://avd.aquasec.com/nvd/cve-2026-78408) | `nsenter --join-cgroup` leaks root cgroup migration authority |
  | [CVE-2026-78409](https://avd.aquasec.com/nvd/cve-2026-78409) | `X-mount.subdir` detached-tree resolution can escape via intermediate symlinks |
  | [CVE-2026-78410](https://avd.aquasec.com/nvd/cve-2026-78410) | Restricted bind mounts do not pin the source, allowing `X-mount.owner/group/mode` abuse |

  Exploitability in this image is low — it runs as an unprivileged `USER app`
  and never calls `mount` — but the fixes were available and the image should
  not ship known-vulnerable packages. CVE-2026-78408 is the reason the pin is
  `-r1` rather than `-r0`; the other six are fixed in `2.42.3-r0`.

  The scan that caught this runs on every push and pull request, plus weekly,
  precisely so CVEs disclosed *after* a commit lands still surface.

### Fixed
- **A failed snapshot no longer leaves a zero-byte JPEG behind.** Frames were
  written straight to their final path, so any partial write — a full disk,
  most obviously — left a 0-byte `.jpg` sitting in the day folder. Those files
  are landmines: ffmpeg's image2 demuxer stops at the first frame it cannot
  decode, so one of them silently truncates that day's video, and if it happens
  to sort first the build fails outright. Snapshots now go to a temp file
  alongside the target and are renamed into place, so a failed write leaves no
  file at all. A single full disk in Sep 2026 left ~1,800 of these across four
  days and cost three days of videos.
- **A corrupt frame no longer passes as a successful build.** `build_video`
  reported the number of frames it *fed to* ffmpeg, not the number that came
  out — so a video truncated at a bad frame was logged as
  `wrote ... (1053 frames, 0.4 MB)` and treated as a clean build. The encode is
  now checked against its input count and fails loudly if it came up short.
  Encoding also happens under a temp name and is only renamed into place once
  verified, so a half-written `.mp4` is never visible to the UI or to pruning.
- **One camera's bad day no longer takes out every camera after it.** An
  unreadable frame raised straight out of `cmd_daily`, so the remaining cameras
  were never attempted and `storage_stats.write_stats()` — which runs at the
  very end — never ran either. That is why the Storage tab could sit frozen on
  days-old figures: the same failure that broke the builds also stopped the
  numbers updating. Each camera is now isolated, and the stats are written even
  when the build fails. The build still exits non-zero if any camera failed.
- **Snapshot pruning no longer accepts a broken video as proof of a build.**
  `prune_old_snapshots` deleted a day's frames once its `.mp4` merely existed,
  never checking it was usable — so a 363 KB, 0.04-second stub from a failed
  encode was enough to authorize deleting the irreplaceable source frames. It
  now refuses to prune behind a video that is unreadable or implausibly short.
- **A failed conditions-log write no longer loses the event permanently.** The
  tag set was marked as "recorded" *before* the line was written, so if the
  write failed — a full disk, again — the next poll saw no change from what it
  believed it had already logged and never retried. A storm could begin and end
  with nothing in the log, leaving no way to rebuild its event clip afterwards
  even though the frames themselves were tagged correctly.
- **A conditions-log failure no longer kills capture.** `conditions.refresh()`
  ran unguarded at the top of the capture loop, so an `ENOSPC` on that write
  propagated out and terminated the process. systemd restarted it 30 seconds
  later, it re-detected the same condition change, and crashed again — a
  restart loop, losing frames on every cycle, for as long as the disk stayed
  full. Weather lookups and log writes are now contained: tags are worth less
  than frames.
- **A truncated conditions-log line no longer breaks a whole date's events.**
  `tag_spans` parsed the log with a bare `json.loads` per line, so one
  half-written line — exactly what an interrupted append leaves — raised and
  took out event building for that date entirely. Unparseable lines are now
  skipped with a warning.
- **Disk usage percentage now matches `df`.** It was computed as
  `used / total`, which ignores that a filesystem's root reserve counts as
  neither used nor free — leaving the gauge reading ~95% on a filesystem an
  unprivileged writer could no longer write to at all.
- **The build indicator no longer vanishes part-way through a build.** A
  `running` status was treated as stale after an hour, measured from when the
  build started — but a full build routinely runs longer than that, so the
  indicator went dark for exactly the builds worth watching. Builds now
  refresh a heartbeat as each camera finishes, and staleness is measured
  against that.
- **A failed build is now visible in the UI.** The header indicator simply hid
  itself when a build failed, so builds could stay broken for days without a
  single sign of it anywhere in the interface. It now reports the last failure
  until a build succeeds.
### Changed
- **Frames are downscaled before deflicker, not after.** The filter chain ran
  `deflicker,scale`, so the deflicker window buffered `deflicker_size` whole
  frames at *source* resolution — ~147 MB for a 5120×1920 camera, versus ~83 MB
  once `max_height` has been applied. On a memory-constrained host that is the
  difference between encoding and swapping. Measured on the reference box, the
  largest camera gained only 1.16× from a second vCPU while the two smaller
  ones gained ~1.73×, because it was blocked on disk (78% iowait) rather than
  CPU. Deflicker smooths exposure variation between frames, which is unaffected
  by doing it after the resize. See the wiki's Storage & Performance page for
  the memory-sizing guidance this produced.

### Added
- **On-demand storage refresh.** The Storage tab now has a **Refresh now**
  button, backed by a new `POST /api/storage/refresh`. The figures were
  previously only rewritten at the end of a successful daily build, so after a
  disk filled, was expanded, or a build failed, the page could quote numbers
  that were days old.
- **Low-storage warning banner.** A banner appears when free space falls below
  10%, below 5%, or is effectively gone, and also when the runway forecast
  drops under a week. Thresholds are on *free* space and runway rather than the
  used percentage alone: this project's own host broke at a reported "98% full"
  — which was 2 GB free against ~1.2 GB/day of growth, about a day of runway,
  and read as perfectly calm right up until writes started failing. The banner
  also says so when the figures behind it are stale.
- **Build progress in the header indicator.** It now reads
  `Building daily videos — 2 of 3 · front-yard · 640/785 (82%)`. The camera
  counter gives the coarse position; within each video, ffmpeg reports its own
  encoded-frame count via `-progress`, which is compared against the known
  input count for a real percentage. Reports are throttled to every 5 seconds,
  and the whole thing degrades quietly — if no progress arrives, the indicator
  falls back to the plain "Building..." message it showed before.
- **Camera availability reporting.** A new **Cameras** tab reports, per camera
  per day, how many frames were captured against how many were scheduled, where
  the gaps fell (with a midnight-to-midnight strip showing the time of day), the
  longest outage, and why frames were missed. Failed snapshots are now recorded
  to a rolling `capture_misses.jsonl` with a classified reason — a camera that
  loses power and a disk that fills both produce a missing frame, and conflating
  them turns "the disk is full" into "all three cameras went offline at once".

  The numbers are reconstructed from the frames on disk rather than from a
  running counter, so history that predates this feature still reports and a
  restarted capture process cannot zero them. Two details that matter: the
  denominator is each camera's own scheduled ticks (its interval, gated on its
  own capture window) rather than wall-clock, or a night camera would read as
  permanently 50% down; and gaps are bounded by that schedule, without which an
  outage running to the end of the day is invisible — there is no later frame
  to measure it against, which is precisely the shape a full disk produces.
  Run against this project's own host it reconstructs a real incident unaided:
  67% on 09/08 with the gap starting at 16:08, 49% on 09/09, and a 00:00–06:51
  gap on 09/10.
- **Build or rebuild a day from the UI.** The Cameras tab takes a date and an
  optional camera; the player gains a **rebuild** button for daily videos. New
  `POST /api/build`, gated by the Config passcode, which validates the date,
  refuses a future one, refuses an unknown camera, and returns 409 if a build is
  already running. Deliberately not routed through `reolapse-daily.service`:
  that unit runs a bare `daily` with no `--date`, which is exactly the case that
  cannot rebuild a past day. The web process already runs as the same user out
  of the same venv, so it spawns the build directly — no sudo grant, nothing
  added to the sudoers file. Builds are detached, since they outlive their
  request by an order of magnitude, and report through the header indicator like
  any other build.
- **Storm and snow sensitivity tiers now say what they trade away.** The slider
  showed only the tier name and its raw numbers (`Conservative — CAPE 1500 J/kg
  · rain 0.5 mm · gusts 80 km/h`), which doesn't tell you what moving it costs.
  Each tier now carries a one-line plain-English description underneath.
- **Dismissable banners.** The update notice and the new storage warning can
  both be dismissed. Dismissals are keyed to the situation — the version, or
  the severity tier — so they come back when something actually changes rather
  than being silenced permanently by one click.

## [0.4.1] - 2026-08-18

### Fixed
- **Tall videos no longer push the player controls off-screen.** The player
  already had a `max-height` meant to keep a video inside the window, but it
  never took effect: it was a percentage of a container that was itself
  content-sized, so the browser resolved it to "no limit". Any timelapse
  taller than the viewport — easy to hit on a high-resolution monitor —
  rendered at full size and shoved the speed/download/delete row below the
  fold. The player now derives a real height from the area around it, so the
  constraint actually applies: an oversized video shrinks to fit the window,
  keeping its aspect ratio, with the controls always visible. Videos that
  already fit are still shown at their native resolution and are never
  upscaled.
- **The Restart services button now actually reloads the page.** It told you
  the page would "disconnect for a few seconds, then reload" — and then never
  reloaded, leaving you on a stale page with no sign the restart had finished.
  The reload was only ever promised, never implemented. It now waits for the
  web service to start answering again and reloads by itself. If the service
  doesn't come back within 45 seconds it says so and points you at
  `systemctl status reolapse-web`, instead of waiting forever.

## [0.4.0] - 2026-08-15

### Added
- **A few small navigation niceties.** The logo/title in the top-left is now
  clickable and takes you back to Daily videos. The version number next to it
  links to that release's notes on GitHub. And when a newer release exists, a
  small banner appears linking straight to its release notes — checked
  against GitHub's releases API, cached for 6 hours so it costs nothing on a
  normal page load, and silent (no banner, no error) if GitHub is unreachable
  or the check fails. New `GET /api/update-check`. A **?** button in the
  top-right opens a small menu linking to the Wiki, GitHub Issues, and GitHub
  Discussions.
- **Storm/snow sensitivity sliders, and a real live-snow threshold.**
  Storm and snow detection thresholds could only be tuned as raw numbers
  buried in the Config page or `config.yaml` — there was no quick "make this
  less trigger-happy" control, and no way to make live snow tagging less
  sensitive at all (the old snow tag was a bare weather-code match with
  nothing to turn down). Both now get a slider on the Config page
  (**Storm detection tuning** / **Snow detection tuning**, under Weather &
  astronomy tagging) with Conservative/Balanced/Aggressive presets;
  Balanced is today's shipped defaults, unchanged. The slider writes
  concrete numbers straight into the existing `events.storm_cape_min` /
  `storm_precip_mm` / `storm_gust_kmh` / (new) `snow_cm_min` keys — no new
  config key is stored for "which preset," so the numbers in `config.yaml`
  are always the whole truth. A raw value that doesn't exactly match a tier
  (hand-edited, or from before this release) renders as "Custom" rather than
  guessing the nearest one. New `events.snow_cm_min` (default `0.0`, cm in
  the reporting interval — not the same unit as the Forecast tab's
  `forecast_snow_cm_min`, which accumulates across a whole day) gates live
  snow tagging the same way the storm thresholds already gate storm tagging,
  and closes the same class of gap the storm-detection corroboration did:
  Open-Meteo reporting measurable snowfall with no 71/73/75 code previously
  produced no snow tag at all. At the default `0.0` this is
  behavior-compatible with the old code-only rule. Both sliders govern the
  Open-Meteo signal only — NWS alerts and station observations are keyword
  matches and always tag regardless (a Winter Storm Warning tags snow no
  matter what's set), which is a pre-existing, now-documented limitation
  rather than a new one. Global only — every camera still shares one
  weather location, so a per-camera threshold would change how
  trigger-happy a camera is about the same measurement, not what it
  actually sees; `events_enabled: false` remains the per-camera opt-out.
- **Config page: App Settings / Cameras tabs.** The Config page was one long
  scroll through nine sections regardless of what you came to change. It's
  now split into two tabs: **Cameras** (the camera list/picker, each
  camera's full settings card, and network discovery) and **App Settings**
  (everything global — Capture, Storage, Daily video, Yearly video, Weather &
  astronomy tagging, Event video clips, Web UI, and Config page access).
  Switching tabs never touches the network or discards an unsaved edit — both
  tabs read and write the same in-memory config, and **Save config** in the
  shared footer still saves everything regardless of which tab is showing.
  The Cameras tab reuses the camera picker introduced for the navbar above,
  selecting by list position rather than name (camera names are editable and
  can transiently collide, e.g. right after "+ Add camera manually", which
  starts every new camera out named the same thing).
- **Navbar rework: a camera picker plus a Daily/Yearly/Events dropdown.**
  Replaces the old row of one pill button per camera (which stopped scaling
  past a handful of cameras) with a single `<select>`, shared by the navbar
  and, further down this list, the Config page's Cameras tab. The three
  video-type pills (Daily/Yearly/Events) become a second dropdown next to it;
  Forecast/Storage/Config stay as pills, since only one of those three is ever
  "active" the way a tab is. On a view that doesn't use a camera (Forecast,
  Storage, Config) the camera picker stays visible but disabled, with a
  tooltip explaining why, rather than hiding and reflowing the header or
  silently doing nothing when changed. Fixes a bug where the camera selection
  reset to the first camera every time a nightly build finished refreshing the
  page in the background — browsing camera 3 no longer bounces you back to
  camera 1 mid-session.
- **Optional event-burst frames in the daily video.** While a storm/snow burst
  is active, capture drops to `events.burst_interval_seconds`, so those
  minutes land in the same day folder far denser than the rest of the day and
  the daily video crawls through them. New `daily_video.include_events`
  (default `false`) leaves frames inside an active burst span out of the
  daily `.mp4` only — the event clip, the yearly frame archive, and the
  frames on disk are all untouched, and a day that was event-tagged end to
  end skips the daily video rather than rendering an empty one (the yearly
  archive still gets that day's frames). Any camera can override the global
  setting with `include_events_in_daily`. Skipped entirely for
  `events_enabled: false` cameras, since they never burst and have nothing
  extra to exclude. Editable from the Config page under **Daily video** and
  each camera's **Weather events**. Defaults to off; existing configs and
  existing daily videos are unaffected.
- **Delete a video straight from the player.** A **delete** button next to
  **download** removes the selected daily, yearly, or event video from disk —
  useful for clearing out a junk clip (camera glare, a false storm trigger)
  the moment you spot it, instead of waiting for retention settings to catch
  it. New `DELETE /api/videos/<camera>/<vtype>/<name>`, gated by the same
  optional Config-page passcode as every other write endpoint (`/api/config`,
  `/api/restart`) — with no passcode set, deletion is open to the LAN, same as
  those. Deleting an event clip also drops its `events.jsonl` entry
  immediately rather than waiting for the next nightly build to notice it's
  gone. `/videos/<camera>/<vtype>/<name>` (the unauthenticated browse route)
  now validates the camera name too, closing a gap where only `name` and
  `vtype` were checked. Existing configs are unaffected.
- **Configurable merge gap for event clips.** Two spans of the same tag close
  together used to always merge into one clip after a fixed 20-minute gap.
  That gap is now `events_video.gap_minutes` (still defaults to 20), with an
  optional `gap_minutes_by_tag` override for individual tags — a slower-moving
  snow event can tolerate a longer lull than a storm before it's split into a
  separate clip. The event-clip builder and the daily video's event-frame
  exclusion filter (`daily_video.include_events`) both reconstruct spans
  through the same resolver, so they always agree on where one event ends and
  the next begins, regardless of which one changes. Editable from the Config
  page under **Event video clips**; per-tag overrides are config-file only.

### Changed
- **`events_video.min_frames` is renamed to `events_video.min_seconds`, and
  now pads short clips instead of dropping them.** The minimum-clip-length
  setting is a duration; a key literally named `min_frames` that actually
  meant "roughly one second per unit" was misleading. `min_seconds` (default
  `5`) is converted to a frame count via `events_video.fps` at build time.
  Every tagged span gets a clip now, even a brief one — a span shorter than
  the minimum is padded out with extra frames from before/after the event
  instead of being skipped, so a real but short-lived storm alert still gets
  a watchable clip rather than silently producing nothing. Existing configs
  keep working unchanged —
  `min_frames` is still honored if `min_seconds` is absent, so a config.yaml
  that already sets `min_frames: 30` keeps its old ~1-second floor forever
  unless you act. To adopt the new 5-second default, replace `min_frames: 30`
  with `min_seconds: 5` in config.yaml, or just open the Config page, which
  migrates it for you automatically the moment you view **Event video clips**.

### Fixed
- **An event still active at midnight produced zero frames and no clip.**
  `tag_spans()` closed a still-open span at end-of-day using a bound that
  formatted as `"000000"`, which a string comparison against frame timestamps
  can never match. Late-running storms/snow events now close at `23:59:59`
  instead, so they get the clip (and, post event-frame-in-daily-video, the
  correct daily-video exclusion) they should have all along.

## [0.3.0] - 2026-08-08

### Security
- Published container images are now **Trivy-scanned before being pushed** to
  GHCR — the publish workflow builds amd64, fails on any fixable HIGH/CRITICAL
  CVE, and only then builds and pushes the multi-arch image. Gates both release
  and `:edge` publishes at publish time (in addition to the existing scan on
  every push/PR to `main`).

### Added
- **Forecast tab: upcoming storms, snow, and moon events.** The counterpart to
  the backward-looking Events tab — the next 10 days of what's worth pointing a
  camera at, so you can plan for a storm instead of finding out afterwards.
  Storms are detected by applying the *same* CAPE/gust/precipitation thresholds
  used for live tagging to forecast hours, so a forecast storm means what a
  detected storm means; retuning the thresholds retunes both. The check runs per
  hour rather than per day, since a day's peak instability and its heaviest rain
  can be twelve hours apart and pairing them would invent storms no real hour
  supports. Rather than invent a confidence score, the tab surfaces what the
  forecasts actually said: probability of precipitation, whether Open-Meteo and
  the NWS agree, and how far out the day is. NWS reaches ~7 days and Open-Meteo
  10, so days 8-10 are marked single-source instead of looking as solid as
  tomorrow. Moon events are computed rather than predicted, so they carry no
  percentage and no uncertainty caveat. New `GET /api/forecast`, cached 30
  minutes; a failed refresh keeps serving the last good forecast labelled with
  its age, because an empty forecast built during an outage is indistinguishable
  from a genuinely calm week. Degrades to moon-events-only with no location
  configured, and works outside the US on Open-Meteo alone. Respects
  `events.weather_enabled` and `events.lunar_enabled`, so a deployment with
  weather tagging off makes no outbound weather calls when the tab is opened and
  one with lunar tagging off never triggers the ephemeris download — the tab
  explains what's switched off rather than just looking empty. Configurable via
  `events.forecast_days` (1-10) and `events.forecast_snow_cm_min`.
- **Per-camera event opt-out.** A camera can now set `events_enabled: false` to
  ignore weather/lunar events entirely — it holds its own `interval_seconds`
  through a storm instead of dropping to `events.burst_interval_seconds`, and no
  event clips are built from its frames. For a camera the weather isn't visible
  from (indoors, a doorway, a tight framing) the burst frames are just disk and
  the clip is a video of nothing happening. The burst interval is now resolved
  **per camera**, so the rest of the setup still bursts normally. Frames are
  still tagged either way, so the metadata stays complete for the search/filter
  features built on it. Defaults to true; existing configs are unaffected.
  Editable from the Config page under each camera's **Weather events**.
- **Per-camera capture schedules.** A camera can now set its own
  `daylight_window` (`enabled`/`mode`/`buffer_minutes`) and `interval_seconds`,
  each falling back to the global `capture` settings independently. This lets a
  single camera record the dark hours — overnight wildlife, a moonrise — while
  the rest keep shooting daylight. A camera can enable its own window while the
  global one is off, or opt out while it is on. Night frames bucket by the
  noon-to-noon day **per camera**, so a night camera in a daytime setup still
  produces one continuous video instead of two halves split at midnight, and its
  build is triggered at its own dawn scoped to just that camera. Editable from
  the Config page under each camera's **Capture schedule**.
- Docker `:edge` image: every push to `main` now publishes a multi-arch
  `ghcr.io/seriesoftubez/reolapse:edge` image (latest development code), the
  Docker parallel to `install.sh`'s `main` option. Run it with
  `REOLAPSE_TAG=edge docker compose pull && docker compose up -d`.

### Fixed
- **Storms were almost never tagged**, so storm bursts and event clips rarely
  fired at all. `storm` relied on Open-Meteo's `weather_code` returning WMO
  95/96/99, which it does in only a minority of real thunderstorms — a storm
  downpour normally reports as *rain showers*. A real deployment ran 19 days
  through repeated storms and logged **zero** storm tags, hence zero event
  videos. `storm` is now corroborated from several signals: NWS alerts (as
  before), **observed** conditions at the nearest NWS station, the WMO code,
  rain combined with high CAPE, and strong wind gusts. CAPE never tags on its
  own — it's convective *potential* and can be high under a clear sky — so it
  only counts alongside actual falling rain. Thresholds are tunable
  (`events.storm_cape_min`, `storm_precip_mm`, `storm_gust_kmh`) and exposed on
  the Config page under **Storm detection tuning**. Replayed against 92 days of
  real hourly weather: storm days detected went from 5 to 17, with 5 dry-hour
  triggers out of 1588 (all genuine gust fronts).
- **A weather API outage no longer cancels an in-progress storm burst.** Every
  source failing produced an empty tag set, indistinguishable from clear skies,
  so a single timeout — and these free services time out regularly — ended a
  burst mid-storm and truncated the event clip. A source that can't be reached
  now keeps its last known tags for `events.stale_grace_minutes` (default: three
  polls) instead of reading as all-clear.
- `upgrade.sh` with an explicit **`REOLAPSE_REF` pointing at a branch** upgraded
  to the wrong code, silently. The ref was used verbatim, but the preceding
  fetch only updates remote-tracking refs — so `REOLAPSE_REF=main` reset to the
  machine's *local* `main`, which is stale on a normal install (it resolved to
  the **v0.1.0** commit on a box last upgraded at v0.1.0) and doesn't exist at
  all on the shallow single-branch clone `install.sh` creates, where the upgrade
  failed outright. The ref is now fetched by name first, which works for
  branches, tags, and SHAs alike. Tag upgrades were unaffected.

## [0.2.0] - 2026-07-14

### Changed
- `install.sh` now installs the **latest stable release** by default (was
  `main`), and prompts between the release and `main` when run interactively.
  Override with `REOLAPSE_REF=` (a tag or `main`); `REOLAPSE_YES=1` takes the
  stable default non-interactively.
- Docker: `docker compose` now runs a **pre-built multi-arch release image**
  from `ghcr.io/seriesoftubez/reolapse` by default (`docker compose pull`);
  building from source (`up -d --build`) still works. Release images
  (amd64 + arm64) are published automatically on each version tag.

### Added
- **Build status indicator**: the web UI header shows "Building videos…" while a
  daily build is running (the build writes `data/build_status.json`, the UI
  polls it), and refreshes the video list when a build finishes.
- **Night mode** (`capture.daylight_window.mode: night`): capture only the dark
  hours (the inverse of the daylight window). A night spans midnight and is
  saved as one continuous video — frames bucket by a noon-to-noon day — and the
  capture service builds each night automatically ~5 minutes after its window
  closes at dawn (the fixed nightly timer can't, since a night finishes in the
  morning).
- Timezone-accurate capture: set `capture.timezone` (an IANA name like
  `America/Chicago`) or let it auto-detect from `events.zip` /
  latitude-longitude via Open-Meteo (cached to `data/timezone.txt`). Capture
  day boundaries and sunrise/sunset now use that zone instead of the host
  system clock, so a misconfigured host can't split days at the wrong hour.
  The Config page shows the auto-detected zone and lets you override it from a
  dropdown of all IANA time zones.

## [0.1.0] - 2026-07-14

Initial public release.

### Added
- Per-camera **daily** deflickered timelapse, built nightly.
- **Yearly "seasons"** timelapse from a permanent hourly frame archive; holds
  off rendering until enough days exist (`yearly.min_days_before_render`,
  default 30).
- **Weather-aware storm bursts** (NWS + Open-Meteo, no API keys) with dedicated
  per-storm event clips.
- **Lunar** event and **astronomical season** tagging (Skyfield), embedded in
  each frame and in video metadata.
- **PTZ-aware** capture — frames taken away from a camera's home position are
  quarantined out of the videos.
- Works **directly** to a camera or **through an NVR** with a single credential.
- **Web UI**: browse and download daily / yearly / event videos, a Storage
  dashboard with a usage forecast, and a Config page with LAN camera discovery
  and an optional passcode gate.
- **10-second minimum** capture interval to protect the camera/NVR.
- Runs on **Linux + systemd** (`install.sh`) or **Docker Compose**, with an
  in-place `upgrade.sh`.
- Running version reported in the web UI header, the API, service logs, and the
  Docker image.

[Unreleased]: https://github.com/SeriesOfTubez/reolapse/compare/v0.8.0...HEAD
[0.8.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/SeriesOfTubez/reolapse/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/SeriesOfTubez/reolapse/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/SeriesOfTubez/reolapse/releases/tag/v0.1.0
