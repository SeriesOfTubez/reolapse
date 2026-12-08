# Changelog

All notable changes to ReoLapse are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims
to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Home "Build nights" panel** under Latest builds: the last 7 nightly builds, newest first, each with
  a duration bar (scaled to the longest of the seven), the time it took, and an OK / Failed / "—" mark
  ("—" where no outcome was recorded, which is every night before 0.7.0). A failed night shows its
  fixed reason and opens the build-failure details; a night that retried missed days lists them
  ("retried Nov 26 ✓"). The two Home columns now end on the same line at 1024 px and wider.
  `GET /api/builds` gains a `nights` list for it, and nightly retry lines in the build history are
  marked `"retry": true`.
- **`storage.build_history_days`** (default 90, 7-3650; a Config field in Storage & retention): how
  long the build history is kept. It was a fixed 90 days. Older lines are hidden at once (the Home
  Builds panel, `GET /api/builds` and the gallery's "Build failed" cards read with it) and dropped
  from the file at the next build.
- **Home "Needs attention" thresholds are settings**, in Web UI & access under "Home dashboard"
  (all apply live; an open Home picks a saved change up within a minute): `webapp.attention_offline_intervals`
  (3, 1-100), `webapp.attention_gap_minutes` (30, 5-1440), `webapp.attention_disk_pct` (90, 50-99) and
  `webapp.attention_disk_warn_pct` (80, 50-99, must be lower than the banner level), which sets the
  Disk tile's warning tone. They reach the page in an `attention` object on `GET /api/availability`.
- **Missed daily videos are retried.** Nothing used to rebuild a camera-day that had frames but no
  daily video (a nightly build killed for lack of memory, or a full disk), and snapshot pruning kept
  those frames forever. The nightly maintenance now rebuilds each such day older than yesterday, up
  to `daily_video.retry_attempts` (3, 1-10) times and `daily_video.retry_per_night` (1, 1-10) per run,
  oldest first; the attempts are in `daily_retries.json` in the storage root, and a failed retry
  shows as a "Build failed" card. A day older than `daily_video.retention_days` is not rebuilt: its
  yearly frames are archived and a `.yearly-archived` marker in the day folder lets snapshot pruning
  remove it. Capture's "never built" warning says when a day has used its retries.
  Deleting a daily video from the Videos page while its snapshots are still on disk leaves a
  `.video-deleted` marker in the day folder, so the retry doesn't rebuild it and the snapshots are
  pruned on schedule (before, they were kept forever for a video that would never come).
- **`webapp.autoplay`** (default off): the setting, its validation and its field in
  `GET /api/videos` exist, but the Videos gallery does not use it and the Config page has no
  checkbox for it (a click on a card is what plays a video). Kept for later.
- **A Videos gallery** replaces the Daily, Yearly and Events views. One nav item, with a type
  control (All, Daily, Yearly, Events), Camera, Tag and When (newest first, a month, or a whole
  year) filters, month sections with sticky headings, a card per video (poster, type chip,
  length, date, camera, size, and an event clip's tag and time span), "YYYY so far" yearly
  cards, hover scrubbing through 12 frames on pointer devices, a pager (24, 48 or 96 per page)
  and a card for each failed build with no video. The filters and the open video live in the
  URL (`#videos?type=daily&camera=front-yard&when=2026-11&page=2&v=front-yard/daily/2026-11-08`),
  so Back and links work; `#daily`, `#yearly` and `#events` redirect to it. A card opens a
  player dialog with speed, Download, Rebuild and Delete, Earlier and Later buttons that walk
  the filtered list across pages (arrow keys, Space and Esc work while it is open), and a strip
  of nearby days.
- **Poster and hover-sprite thumbnails for every video** (`<name>.jpg` and `<name>.sprite.jpg`
  beside the mp4), made by ffmpeg after each build; a thumbnail failure is logged and never
  fails the build. The nightly daily build also makes any that are missing, so existing
  installs backfill on the first night with no step to take; `python build_timelapse.py thumbs`
  (optionally `--camera`) does it by hand. Deleting a video, every retention path and a nightly
  sweep remove the thumbnails with it.
- **`storage.sprite_detail`** (`fast`, the default, or `exact`) and a Config select, "Hover-preview
  detail", in Storage & retention. Fast reads only keyframes for the hover preview (about 4 s for a
  long daily on a 2-core host); Exact decodes every frame (about 2 min for the same video). It
  applies to videos built from now on. **Redo previews now** and **Redo tonight** buttons (with
  Cancel while one is queued) remake the preview of every existing video with the current setting:
  `python build_timelapse.py thumbs --redo [--camera X]`, `POST /api/build` with
  `{"kind": "thumbs", "redo": true}`, or a queued request (`POST` and `DELETE /api/sprite-redo`,
  a `sprite_redo.request` file in the storage root) that the nightly build runs and then deletes.
  The old preview stays until its replacement exists; a redo also makes any missing poster. A redo shows in the header indicator and
  writes no build-history line.
- A failed `POST /api/build` launch no longer puts the exception text in the response.
- **A clock readout and event spans in the player** for daily and event videos built from now
  on: the build writes `<name>.frames.json` (the local time of every frame), the player shows
  "clock 11:02" as it plays and draws each recorded storm, wind or snow span on a timeline bar.
  Videos built before this have neither (their source frames are usually gone), and nothing
  breaks.
- `GET /api/videos` takes `type`, `camera`, `tag`, `when` (`newest`, `YYYY-MM` or `YYYY`),
  `page` and `per` (24, 48 or 96) and answers `{items, yearly, failed, total, page, pages, per,
  facets}`; with none of them it returns the full list as before (Home and MQTT use that), now
  with `poster`, `sprite` and `frames` URLs for the files that exist. `/videos/<camera>/<type>/`
  serves the three sidecar suffixes beside an existing video, and nothing else.
- **A Home page** is now the landing view (the first item in the header). A
  "needs attention" banner appears only when something does (a camera with no
  frame for more than three intervals while it should be capturing, a gap of 30
  minutes or more today, a failed last build, a disk 90% full); four stat tiles
  (cameras online, captured today, disk, builds in the last 7 days); a card per
  camera with its latest frame, a status badge, the last frame's time and a
  14-day capture bar strip; the newest videos with their length and size, and
  failed builds with a Details dialog; the next noteworthy forecast days, the
  next solstice or equinox, the next daily build and a storage breakdown. Every
  panel loads on its own and shows a short note with Retry if its request
  fails; the page refreshes every minute while the tab is visible. Home is
  public, like Videos, Forecast and Storage, and offers no Rebuild or Delete.
- `GET /api/builds?days=7` (unauthenticated) returns the finished builds in
  `build_history.jsonl` (one line per daily, yearly or event build, written by
  `build_timelapse.py`, kept 90 days) with `built`, `failed` and `avg_seconds`.
  A failed build's `reason` is a fixed phrase, never exception text.
- `GET /api/cameras/<camera>/latest.jpg?w=480` returns a downscaled copy of the
  newest frame (only `w=480`, so the public route can't be made to re-encode on demand), made with ffmpeg once per new frame and
  kept under `<storage root>/thumbs/latest/` (about 40-80 KB instead of up to
  1.4 MB). Without `w` the full-size frame is served as before; if ffmpeg is
  missing or fails the full-size frame is served instead.
- `GET /api/videos` now includes `duration_s` (read from the MP4 header, no
  ffprobe) and `built_at` for each video. `GET /api/availability` includes a
  `latest` entry per camera (newest frame, its age, whether the camera should
  be capturing now). `GET /api/forecast` includes `next_season` (the next
  solstice or equinox, named for the hemisphere; only when lunar or season
  tagging is on, so it never starts the ephemeris download) and `schedule`.
- **A "Records" chip on forecast storm, snow and wind events** (a button; hover,
  focus or tap shows why): when weather tagging is on and the event's tag is in
  your burst tags or event clip tags, it says what the event would trigger and
  which cameras would take part. Snow applies the sensitivity slider's
  `snow_cm_min` to each forecast hour (approximate). Inline icons for wind,
  storm, snow, moon and camera appear on the Forecast tab and on event clips in
  the Events list.
- **Home Assistant integration over MQTT (phase 1, read-only).** An optional
  `mqtt:` section (off by default; also on the Config page) publishes ReoLapse's
  state to an MQTT broker using Home Assistant discovery: per camera, last
  capture time, a capture-problem sensor, misses today and the latest frame;
  plus burst state, active conditions, build status, a "video built" event,
  disk free / storage used / runway, the next forecast event and update status.
  Nothing in Home Assistant can command ReoLapse. The broker password is a
  `${MQTT_PASSWORD}` reference like camera passwords, and TLS always verifies
  the broker's certificate. It runs in the capture service, so entities show
  unavailable when capture is down; MQTT settings apply without a restart (see
  "Capture applies config changes" below). See the new Home Assistant wiki page.
- `GET /api/cameras/<camera>/latest.jpg` serves a camera's newest frame
  (unauthenticated, like the video pages; `Cache-Control: no-store`).
- New dependency: `paho-mqtt`.
- **The web app runs under Gunicorn** (gthread workers, 2 workers x 8 threads by
  default) in the systemd unit and in Docker Compose, instead of Flask's
  development server. `python webapp/app.py` still starts the development
  server for local use. New dependency: `gunicorn`.
- New optional `webapp:` settings, all documented in `config.example.yaml`:
  `workers` and `threads` (restart the web service to apply), `session_hours`
  (applies to new logins), `login_max_failures` and `login_window_seconds`
  (apply immediately). Out-of-range values are rejected on save; the lockout
  can't be turned off. All five are on the Config page (Web UI section, in
  Server and Sign-in groups), with their ranges served by `GET /api/config`.
- The systemd web unit gets `StateDirectory=reolapse`: `/var/lib/reolapse`
  holds `web-state.sqlite3` (mode 0600, local disk, created by systemd, so
  `install.sh`/`upgrade.sh` need no changes). It contains only hashed session
  tokens and failed-login timestamps. In Docker it lives in the data volume.

### Changed
- The nightly maintenance (thumbnail backfill, retries of missed daily videos, preview redo,
  orphan sweep) now runs after the build time and the storage stats are recorded, so a step that
  gets the process killed can no longer cost that night's build-time record or stats.
- **Videos no longer autoplay** when a view opens: the player loads metadata only until you
  press play (or click a card, or use Home's Play link, which plays at once). A refresh after
  a build never closes or restarts the player.
- **Config: one "Next build" tag per section** where most settings apply at the
  next build (Video, Yearly video, Event clips, Storage & retention), instead of
  the same tag on every field. Fields that differ keep their own tag: "Applies
  now" for a live setting, the restart tag as before.
- **Past days in the capture availability report are cached** on disk
  (`availability_cache.json` in the storage root, keyed by the day's snapshot
  folder, its daily video and the capture schedule), so a 14-day report no
  longer re-counts the frames of every pruned day. Today is always computed
  live. On a three-camera host the 14-day report took 5-6 s before.
- **The web UI's navigation, dialogs and other views follow the new design
  (RL-21 phase 3).** One header row (Home, Videos, Forecast, Storage,
  Capture health, Config; the nav scrolls sideways on a narrow screen). Confirmations and errors are
  in-page dialogs and toasts instead of the browser's `confirm`/`alert`; the
  failed-build indicator opens one. Videos: playback speed is a button group,
  Delete is set apart, and event clips read "Storm · 14:32". Forecast: quiet
  days collapse into one line, the day chip says "60% chance of rain", and
  "weather tagging is off" is a neutral note with a button to that setting.
  Storage leads with its verdict (a healthy runway is green, not the accent
  colour). The Cameras page is now **Capture health**, with one Build control
  in its header. Folds ease open; reduced-motion settings are respected.
- **The Config page says when each setting applies.** A quiet "Next build" tag
  marks settings only the build reads, and "Web restart" / "Capture restart"
  marks the five that need one. After a save the footer line names what
  actually happens, e.g. "Saved · capture applied it at 14:02:07", "Saved ·
  applies at the next build", or "Saved · needs a web restart"; the Restart
  services button turns yellow only while a restart is pending. Hints that
  still said MQTT needs a capture restart were rewritten (it applies live).
  A pending restart is judged against what the services are running with, not
  the previous save, so a later unrelated save no longer hides it.
  The longest visible hint summaries were shortened, with nothing removed.
- **Capture applies config changes without a restart.** It checks `config.yaml` every few seconds and switches to a saved change by itself, keeping pending night builds and any active burst; new weather thresholds apply at once. A config it can't load or validate is logged once and the previous one stays in force (startup warns about the same problems). MQTT reconnects only when its settings, the camera list or the time zone change. Capture records what it loaded in `capture_config.json` under the storage root. Still restart-only: `storage.root`, and the web server's host, port, workers and threads.
- **Wind is its own event (`wind`), no longer a kind of `storm`.** Gusts at or
  above `events.wind_gust_kmh` (default 60 km/h) now tag `wind`, live and in
  the forecast; `storm` means a thunder code, CAPE with rain, or an NWS
  thunderstorm/tornado/hurricane alert. A day can carry both. NWS "high wind",
  "wind advisory" and "extreme wind" alerts, and an observed "squall", tag
  `wind`. The Config page gets a **Wind detection tuning** slider
  (Conservative 80 / Balanced 60 / Aggressive 45 km/h) and the Storm slider
  loses its gust number; both sliders land on the same named tier as before.
  `wind` can be picked under Burst tags and Event video clips like `storm`
  and `snow`.
  **Upgrading keeps behaviour:** `events.storm_gust_kmh` is still read when
  `wind_gust_kmh` is absent, and a config that still has it and does not
  mention `wind` records `wind` wherever it lists `storm` (burst capture, event
  clips, the Home Assistant burst sensor). Opening the Config page renames the
  key and writes `wind` into the lists; save once and the config is explicit.
- **The Forecast tab labels weather honestly.** Storms say "Thunderstorms" and
  show the chance of *rain*, not a chance of a storm, and only quote a peak
  gust when it also cleared the wind threshold. Wind shows as "Windy" with its
  peak gust and hours and no probability (the forecast APIs publish none). One
  summary per day per kind. The Home Assistant "Next forecast event" sensor
  follows (e.g. `Windy on 2026-12-07`).
- **Logins now survive a web restart.** Sessions and the failed-login window
  moved from process memory to SQLite so every Gunicorn worker shares them, so
  pressing Restart services no longer logs you out. Changing or clearing the
  passcode still logs every session out. Only a hash of each session token is
  stored. If the state database can't be opened, logins return 503 and
  passcode-protected pages stay locked (it never fails open); a passcode-free
  install doesn't use the database at all.
- **A change to `config.yaml` now reaches the web app without a restart,**
  whether it was saved from the Config page (in any worker) or hand-edited:
  each worker reloads the file when it changes, keeps the last good config if
  the new one is broken (logging one error), and recovers on the next good
  edit. Capture and builds still need a restart. `config.yaml` is now written
  in place under a file lock and read under a shared lock, so a reader can't
  see a half-written file.
- The failed-login limit now counts an attempt before the passcode is checked,
  so a burst of simultaneous guesses can't overshoot it.
- The Restart services button now says whether capture actually restarted
  ("Capture restarted at …"), and saving a changed `storage.root` on the Config
  page reminds you to re-run `upgrade.sh`. Saving the config no longer copies
  file metadata onto `config.yaml.bak` (it only rewrites the contents).
- **Python 3.10 or newer is now required.** PyYAML 6.0.4 dropped Python 3.8
  and 3.9, so on those versions pip can't satisfy `requirements.txt`. The
  Docker image (Python 3.12) isn't affected. For bare-metal installs this rules
  out Ubuntu 20.04 and Debian 11 system Python; Ubuntu 22.04+ and Debian 12+
  are fine.

### Fixed
- The build-failure dialog's log hint named only `reolapse-web`; nightly builds log under `reolapse-daily` and night-mode builds under `reolapse-capture`, so it now names all three.
- `build_status.json` `started_at` (also published over MQTT) showed the time of the latest
  heartbeat instead of when the build started.
- `GET /api/availability` and `POST /api/storage/refresh` no longer return
  exception text in their error responses (it goes to the web service log).
- **Only one build runs at a time.** Builds could overlap (two web requests,
  two cameras' night builds, the nightly timer during a manual build, or the
  three Docker containers). `build_timelapse.py` now takes a lock file in the
  storage root (`build.lock`). The nightly timers, the Docker scheduler and
  night-mode builds pass `--wait` and wait up to the new
  `storage.build_lock_wait_minutes` (default 360) for the running build; a
  manual run while a build is running exits 75 ("try again later") unless given
  `--wait`.
- **A build killed partway left gigabytes behind for good.** A reboot, an
  out-of-memory kill or a full disk mid-build left the encoder's working
  folder (`videos/<camera>/<type>/timelapse_*`) and a half-written
  `.mp4.part` in place, and nothing ever removed them. One install had two
  such folders from August holding 4.5 GB. Each build now deletes leftovers
  older than `storage.stale_build_cleanup_hours` (default 24, `0` turns it
  off, also on the Config page). It never runs while another build is running.

### Security
- The Forecast tab's API (`/api/forecast`, no login needed) no longer passes raw fetch errors to the browser. A failed Open-Meteo, NWS or location lookup used to quote the exception text, and a connection error includes the request URL with your latitude and longitude (a geocoding error, the ZIP). The page now gets a short reason ("timed out", "could not connect", "HTTP 503"); the full error is in the web service log. Found by CodeQL (py/stack-trace-exposure).
- **Identifying a camera no longer sends its password back on a network error.** The Discover tab's **Identify** step returned the raw error, and a connection error's text includes the request URL, which carries the camera's username and password. It now says "could not identify the device; see the web service log", and the log gets only the error type.
- Capture no longer writes a camera password to its log or the capture-miss record. Snapshot errors were already redacted, but only the password exactly as typed: the request URL holds it URL-encoded, so a password with `&`, `#`, `+`, `/` or a space got through. A failed PTZ home-position check logged the error unredacted.
- Config-page errors no longer quote exception text or server file paths: saving the config, changing the passcode, deleting an event clip whose index update fails, a missing config file and an unavailable login-state database each return a fixed message, and the cause (with the path) goes to the web service log. Found by CodeQL (py/stack-trace-exposure).
- The logs no longer show your location. Resolving `events.zip` and auto-detecting the timezone used to log the ZIP and the latitude/longitude, and a failed weather, timezone or ZIP lookup logged the request URL, which holds them. Those lines now give only the error type and HTTP status. Found by CodeQL (py/clear-text-logging-sensitive-data).
- **The services no longer run as the account that installed them.** On
  systemd installs, capture, the web app and the nightly builds now run as a
  dedicated no-login `reolapse` user inside a systemd sandbox
  (`NoNewPrivileges`, `ProtectSystem=strict`, no capabilities, restricted
  syscalls and address families; writes allowed only to the storage root and,
  for the web service, `config.yaml`/`config.yaml.bak`). Before, they ran as
  whoever ran `install.sh` (`ubuntu` on cloud images, with passwordless sudo
  for everything), and the web app listens on `0.0.0.0`, so code execution in
  it meant root. The Config page's **Restart services** button no longer needs
  a sudoers rule: the web app writes a trigger file and a root-owned systemd
  path unit does the restart (rate-limited). `deploy/reolapse.sudoers` and
  `REOLAPSE_SKIP_SUDOERS` are gone, and the upgrade deletes
  `/etc/sudoers.d/reolapse`. `REOLAPSE_USER` renames the service account.
- **Upgrade note.** `upgrade.sh` migrates an existing install automatically
  (creates the user, changes ownership, rewrites the units, prints each step;
  a second run changes nothing). **Upgrading from 0.6.x with `bash upgrade.sh`
  from the install dir takes two runs:** the first runs the old script, which
  updates the code but still runs the services as you; run it again to migrate.
  `curl … | bash` fetches the new script and needs one run. From now on
  `upgrade.sh` hands over to the version it just checked out, so this won't
  recur. If you change `storage.root` later, re-run
  `upgrade.sh` so the sandbox allows the new path; capture refuses to start
  and logs why if it can't write there. **Downgrading to 0.6.x afterwards needs
  the files handed back first:**
  `sudo chown -R <admin>:<admin> <storage root> $DEST/config.yaml* $DEST/.env`
  (for a default install: `sudo chown -R "$(id -un):$(id -gn)" /opt/reolapse/data /opt/reolapse/config.yaml* /opt/reolapse/.env`).
- PyYAML minimum raised to 6.0.4, which fixes exponential merge-key expansion
  (yaml/pyyaml#937): a small YAML document using `<<:` merge keys could use
  enormous CPU and memory while parsing. The Config page parses YAML posted
  from the browser, so this was reachable from the web UI.
- **Container images are now signed and attested.** From 0.7.0, every image on
  GHCR is signed with cosign (keyless) and carries build-provenance and SBOM
  attestations; a release image is never overwritten once published. How to
  check one: the Security page of the wiki.
- **CI hardening.** Scanners are pinned (actions by commit, scanner images and
  binaries by digest or checksum), results go to the repository's code scanning,
  CodeQL and Hadolint were added, the tests run on Python 3.10 and 3.12, the base
  image is pinned by digest, and Dependabot waits a week before offering a new
  release.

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

[Unreleased]: https://github.com/SeriesOfTubez/reolapse/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/SeriesOfTubez/reolapse/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/SeriesOfTubez/reolapse/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/SeriesOfTubez/reolapse/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/SeriesOfTubez/reolapse/releases/tag/v0.1.0
