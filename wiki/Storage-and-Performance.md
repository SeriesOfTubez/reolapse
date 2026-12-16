# Storage & Performance

## Storage estimates

<p align="center">
  <img src="https://raw.githubusercontent.com/SeriesOfTubez/reolapse/main/assets/screenshot-storage.png" width="820" alt="ReoLapse Storage page: a runway forecast, stat cards for disk used, snapshots, daily videos and yearly archive frames, and a per-camera usage table">
</p>

The **Storage** tab in the web UI shows live per-camera and system-wide usage
and daily growth (`storage_stats.py`, refreshed after every nightly build —
no guessing required once it's running). Before you get there, here's real
data from the reference deployment (3 Reolink cameras of different
resolutions, 1 frame/minute, all-day capture) to help you size disk up front:

| Camera | Resolution | Avg JPEG size | Raw snapshots/day | Daily video/day |
|---|---|---|---|---|
| Reolink Wired WiFi Doorbell | 2560×1920 (4.9 MP) | ~450 KB | ~0.6 GB | ~200 MB |
| Reolink TrackMix WiFi (Wide Cam) | 3840×2160 (8.3 MP) | ~1.3 MB | ~1.8 GB | ~290 MB |
| Reolink OMVI 3i WiFi (Fixed Cam) | 5120×1920 (9.8 MP) | ~1.7 MB | ~2.4 GB | ~470 MB |

Rough rule of thumb: **~0.1–0.2 MB per megapixel per frame**, varying with
scene complexity and each camera's own JPEG quality setting — the range above
spans 3 real cameras and isn't a tight line, so treat it as a ballpark, not a
formula. For a precise number, check the actual size of a few files in
`data/snapshots/<camera>/` and multiply by how many frames/day you'll capture
(`86400 / capture.interval_seconds`, or less if `start_time`/`end_time` is set).

What accumulates and what doesn't, and how to bound each:

- **Raw snapshots** are a *rolling window* — pruned `storage.keep_snapshots_days`
  after each day's video builds, so this cost is already bounded by default.
  Pruning checks that the video is actually *usable* first, not merely that the
  file exists: a day's frames are irreplaceable, and a truncated or unreadable
  video is no proof the day was built successfully. A day sitting behind a bad
  video keeps its frames and logs a warning instead — rebuild it (see
  [Camera Availability](Camera-Availability)) and the space is reclaimed on the
  next pass.
- **Daily videos, yearly videos, and event clips default to forever** (`0` in
  `daily_video.retention_days`, `yearly.retention_years`,
  `events_video.retention_days`) but each is independently configurable. In
  the reference 3-camera deployment, daily videos alone grow by **~0.9
  GB/day** — roughly **28 GB/month** or **340 GB/year** — unbounded by
  default, before adding storm/snow clips or a fourth camera.
- **Yearly *archive frames* (`data/yearly_frames/`) are never prunable, by
  design** — that's the permanent, irreplaceable source the yearly video is
  built from. This is why pruning a *yearly video* is cheap and safe: its
  frames are untouched, so `build_timelapse.py yearly --year YYYY`
  regenerates it any time. The frame archive itself is small regardless
  (well under 100 MB/day across 3 cameras) — it's not what threatens your disk.

### Retention & the storage forecast

The Storage tab shows your **current retention settings** for all four tiers
side by side, plus a **forecast**: it computes the eventual steady-state size
of every tier that has a retention limit set, and a growth rate for whatever
doesn't (the yearly archive frames always contribute here, since they can't
be bounded). From that it reports one of three verdicts against your current
free disk space:

- **Runway** — some tier still grows forever; shows how long until disk
  fills at the current rate (e.g. "~20 days").
- **Headroom** — every tier is bounded and there's room to spare once each
  reaches its ceiling.
- **Shortage** — the bounded tiers' ceilings alone already exceed your free
  space, before any unbounded growth is even considered. It also says when
  the disk actually fills at today's rates ("disk full in ~3 months"): a
  shortage means the retention settings need more than the disk has, not
  that it is full now.

The rates are measured from what is on disk. Snapshots use the average size
of the complete days kept (so storm-burst days count), and event clips are
spread over how long ReoLapse has been recording (from the oldest yearly
archive frame, daily video or clip), capped at the events retention.

This recalculates after every nightly build, so it tracks reality as your
retention settings, camera count, or event frequency change — no manual math
required.

### Low-space warnings, and keeping the figures honest

A banner appears when free space drops below **10%**, below **5%**, or reaches
the "full" mark (`webapp.attention_disk_full_mb`, 500 MB by default), and also
when the **runway forecast falls under a week**. It can be dismissed, and
returns if the situation gets worse.

The thresholds are on free space and runway rather than the used percentage
alone, because that percentage on its own is a poor alarm. The reference
deployment broke at a reported **98% full** — which was 2.0 GB free against
~1.2 GB/day of growth, about 1.4 days of runway, and read as perfectly calm
right up until writes started failing.

**The disk figures are live.** The Disk tile on Home, the header banner, the
Storage tab and the Home Assistant free-space sensor read the disk when you look.
Before 0.8.0 they came from `storage_stats.json`, which is only written at the
end of a build, so a disk that filled up at lunchtime still read "14.8 GB free"
that evening. The rest of the Storage tab (per-camera sizes, growth rates) still
comes from the last build, and **Refresh now** recomputes it on demand.

**Heavy days.** The runway forecast uses average daily growth, and a snow or
storm day can add several times the average: snapshots every 10 seconds, plus
the event clips. So there is a second check. ReoLapse finds the heaviest of the
last 14 complete days and warns when free space is less than that day added,
for example "A heavy day here adds about 32 GB (Dec 13) and only 22 GB is free."
`webapp.attention_heavy_day_pct` (default 100) sets the margin as a percentage of
that day; 0 turns the check off.

**When the disk is full.** Capture can't save frames, and Home says so. Each
affected camera reads **Can't save** instead of Offline, and there is one line,
"The disk is full: frames can't be saved", rather than one per camera. Capture
keeps the reason in `capture_status.json`, a small file it creates at a fixed
size and only ever overwrites, so it can still be updated when there is no free
space at all. On copy-on-write filesystems (btrfs, zfs) even an overwrite can
need space, so there it's best effort. A camera that can't save for another
reason, such as a read-only filesystem or a permissions problem, gets its own
line saying which.

Note also that the percentage is computed the way `df` reports `Use%` —
`used / (used + free)`. Where a filesystem sets a root reserve (ext4 defaults to
5%, though cloud images often ship with none) those blocks belong to neither
figure, so `used / total` would read ~95% on a filesystem an unprivileged
writer could no longer write to at all.

### Thumbnails

Every video has two small images beside it, `<name>.jpg` (a poster, 640 px wide) and
`<name>.sprite.jpg` (12 frames in a row, for the hover preview in the Videos gallery), and
daily and event videos built since the gallery arrived also have `<name>.frames.json` (the
clock time of each frame, for the player's clock readout and event spans). They are small
(tens of KB) and are deleted with the video by every path, by retention too.

The nightly daily build makes any poster or sprite that is missing, so an upgraded install
fills in its old videos on the first night. To do it by hand (it waits for a running build
like any other, and skips videos that already have them):

```bash
python build_timelapse.py thumbs                  # every camera
python build_timelapse.py thumbs --camera front-yard
```

`.frames.json` is not made for old videos: the frames it describes are usually gone.

#### Hover-preview detail and redo

`storage.sprite_detail` (Config > Storage & retention > "Hover-preview detail") decides how the
12-frame hover strip is read:

| Value | What it does | Measured cost (2-core host) |
|---|---|---|
| `fast` (default) | reads only keyframes; a clip with fewer than 6 keyframes is decoded in full | about 4 s for a 250 s, 896 MB daily; about 30 min to make the previews of 311 videos |
| `exact` | decodes every frame | about 2 min for that daily; a full redo can take hours |

Posters are the same either way. The setting applies to videos built from now on. To remake
the previews of videos that already exist with the current setting (the old preview stays until
its replacement is made, and a failure keeps it). A redo also makes the poster of any video that
has none, so the cards have pictures too; existing posters are kept:

```bash
python build_timelapse.py thumbs --redo                  # every camera
python build_timelapse.py thumbs --redo --camera front-yard
```

The Config page has the same as two buttons: **Redo previews now** (starts it like a manual
build, so it waits for nothing and is refused while another build runs) and **Redo tonight**
(queues a `sprite_redo.request` file in the storage root; the nightly daily build runs the
redo after its normal backfill and deletes the file only when the redo has run to the end).
**Cancel** removes a queued request. A redo shows in the header build indicator ("12 of 311 ·
front-yard") and is not recorded in the build history.

### Deleting a video by hand

The player has a **Delete** button, for clearing out
a junk video (camera glare, a false storm trigger) the moment you spot it
instead of waiting on retention settings to catch it. What deleting each
video type actually costs differs, and the confirmation dialog states the
real rule rather than a generic warning:

- **Yearly videos are always rebuildable** — `build_timelapse.py yearly
  --year YYYY --force` regenerates one any time, since the frame archive it's
  built from is never pruned.
- **Daily and event videos are only rebuildable while their source frames
  still exist** — `build_timelapse.py daily --date YYYY-MM-DD --camera X` (or
  `events` for an event clip), which only works within
  `storage.keep_snapshots_days` of that day. Past that window, deletion is
  permanent.

Deleting an event clip also drops its `events.jsonl` index entry immediately,
rather than waiting for the next nightly build to notice the file is gone.
Deleting a daily video while its snapshot frames are still on disk marks that
day's frames folder (`.video-deleted`), so the nightly retry won't rebuild it
and the frames are pruned on their normal schedule (`storage.keep_snapshots_days`).

This is a write/delete action, so it's gated by the Config-page passcode when
one is set — see [Security](Security).

### Missed daily videos

A camera-day can end up with frames but no daily video: the nightly build was
killed (out of memory) or the disk was full. Snapshot pruning never deletes
frames whose video doesn't exist, so the nightly maintenance retries them:

- Only days before yesterday, oldest first.
- At most `daily_video.retry_per_night` days per night (default 1) and
  `daily_video.retry_attempts` tries per day (default 3). A try counts even if
  the build is killed.
- A failed retry shows as a "Build failed" card in Videos. After the last try,
  capture's log says "gave up after N retries; rebuild it from the Capture
  health tab".
- A day older than `daily_video.retention_days` isn't rebuilt (retention would
  delete the video). Its yearly frames are archived, then its snapshots are
  pruned.

Attempts are kept in `daily_retries.json` in the storage root.

## Performance

### Sizing: memory first, then CPU

**Give the machine at least 2 GB of RAM — more than it needs for CPU.** Build
time is dominated by `libx264`, but on an undersized box the encode does not
fit in memory and the build becomes disk-bound instead, at which point extra
vCPUs buy you very little.

The reference deployment is a Proxmox VM (Ubuntu 26.04 cloud image) on an Intel
N95 host, with 3 cameras at 1 frame/minute. Measured per-frame encode times,
1 vCPU vs 2 vCPU, both at **1 GB RAM**:

| Camera | Source | Scaled to 1440 | 1 vCPU | 2 vCPU | Speed-up |
|---|---|---|---|---|---|
| Doorbell | 2560×1920 | 1920×1440 | 0.485 s/frame | 0.283 s/frame | **1.72×** |
| TrackMix | 3840×2160 | 2560×1440 | 0.792 s/frame | 0.456 s/frame | **1.74×** |
| OMVI 3i | 5120×1920 | 3840×1440 | 2.027 s/frame | 1.741 s/frame | **1.16×** |

The two smaller cameras scale almost ideally with the second core. The largest
one barely moves — at 1 GB RAM its encode holds ~564 MB resident, the host
starts swapping, and `top` shows **78% iowait against 13% user time**. It is
waiting on disk, not computing. That one camera is ~64% of total build time, so
the bottleneck for the whole build is memory, not cores.

Rules of thumb:

- **Under ~4 MP per camera:** 1 GB works; add vCPUs for close to linear gains.
- **Above ~4 MP, or more than two cameras:** **2 GB minimum**, 4 GB comfortable.
  Below that, adding vCPUs is largely wasted.
- Swap is not a substitute. It is on the same disk the build reads frames from
  and writes video to, so swapping competes with the build's own I/O.

### Where the memory goes

Two parts of the encode dominate, and both scale with resolution:

- **The deflicker window** buffers `daily_video.deflicker_size` whole frames.
  These are buffered *after* the downscale, so `max_height` bounds them: at
  `deflicker_size: 10` and 3840×1440 that is ~83 MB.
- **x264's rate-control lookahead** holds `rc-lookahead` frames at output
  resolution — **40 frames** on the default `medium` preset, ~330 MB at
  3840×1440. This is usually the larger of the two.

So a single 5120×1920 camera at `max_height: 1440` and `preset: medium` needs
roughly 450–550 MB for the encode alone, before Python, the OS, and page cache.

### If you cannot add memory

In rough order of effect:

- **A faster `preset`** (`veryfast`, `faster`). This cuts `rc-lookahead`
  sharply — by far the biggest single memory saving — at the cost of a larger
  file for the same `crf`.
- **Lower `daily_video.max_height`** (1080 instead of 1440 cuts frame bytes
  ~44%, and shrinks both buffers above).
- **Lower `deflicker_size`**, or set it to `0` to disable deflicker entirely.
- **Raise `capture.interval_seconds`** — fewer frames per day to encode.

All are editable from the Config page.

### Build time in practice

Cameras build **sequentially, one at a time**, so total build time is roughly
the sum of each camera's encode. On the 1 vCPU / 1 GB reference box with 3
cameras and a full day each (~1440 frames), nightly builds ran **49–85
minutes**, varying with frame count and scene complexity. Within a single
camera, `libx264` threads across whatever cores are available (diminishing
returns past ~8 threads) — but only once the encode actually fits in RAM.

The Storage tab tracks your **own** build times (an "avg build time" figure in
its footnote, averaged over the last 60 nightly builds) — that's the number to trust for
your hardware and camera count, not the reference figures above. Reports from
other hardware are welcome.

### Hardware encoding (VAAPI)

Encoding is the slow part of a build, so ReoLapse can hand it to a GPU. It uses
VAAPI (`h264_vaapi` in ffmpeg), which on Linux means an Intel GPU
(the iGPU in most Intel CPUs, or an Arc card) with Intel's media driver. It is
used for daily, yearly and event videos alike, and for nothing else: posters,
hover-preview sprites and the web UI's latest-frame thumbnails stay on the CPU.

Measured on one machine (an N95 mini PC with its iGPU, Intel media driver
26.1.2, ffmpeg 8.0.1; 1,440 frames of 3840×1440, bitrate cap 30 Mbps):

| Encoder | Time | Bitrate | SSIM |
|---|---|---|---|
| libx264 (software) | 473 s | 30.4 Mbps | 0.947 |
| h264_vaapi (QVBR) | 78 s | 30.4 Mbps | 0.930 |

About 6 times faster for the same file size, at slightly lower quality
(SSIM is a similarity score, 1.0 = identical). If you would rather have the last
bit of quality and can wait, set `daily_video.encoder: software`.

**How it chooses.** `daily_video.encoder: auto` (the default) tests the GPU with
a tiny encode at the start of every build. If that works, the build uses it;
if the node is missing, not readable, the driver is absent or the test encode
fails, the build uses libx264 and says why in its log:

```
encoder: h264_vaapi (QVBR) on /dev/dri/renderD128
encoder: libx264 (VAAPI unavailable: missing device)
```

A hardware encode that fails part-way is retried once in software, so the GPU is
never the reason a day has no video. Which encoder made each night's videos shows
in Home → Build nights, and in `build_history.jsonl` (`encoders`).

**How the quality settings map.** With a bitrate cap (the default 30 Mbps) the
GPU uses its quality-with-ceiling mode (QVBR) with **Quality (CRF)** as the
quality target and the cap as the ceiling; GPUs without QVBR use plain VBR at the
cap. With no cap it uses constant quality with CRF as the QP. **Encode preset**
applies to software only. Hardware H.264 cannot encode wider than 4096 px, so
the picture is scaled down to fit (a 5120×1920 camera is encoded at 4096×1536).

**Who can use it.** Intel is tested and shipped. AMD is not supported yet
(tracked as RL-48: it needs testing on real hardware); NVIDIA (NVENC) and the
Raspberry Pi's encoder are not supported. Where the probe fails, builds are
software, exactly as before.

**Why web and capture don't encode any more.** To keep the GPU's driver out of
the one process that listens on your network, only build runners hold the
GPU. The web UI's Rebuild button and capture's night-mode builds now *queue* a
build (a small file in `<storage root>/build_requests/`) and a runner executes
it within seconds: `reolapse-build.service` on a systemd install, the scheduler
container on Docker. The header shows "Queued" until the build starts, and
"Queued … since 14:07" if it has waited a minute: that means the runner isn't
running (`systemctl status reolapse-build.path`, or the scheduler's logs).
Everything still goes through the one build lock, so builds never overlap.

#### systemd install

`install.sh` and `upgrade.sh` do the setup when a GPU render node
(`/dev/dri/renderD*`) exists:

- They look at the GPU vendor. For an Intel GPU without the driver they ask
  *"Install intel-media-va-driver (plus vainfo)?"* (default **no**) and run
  `apt-get install -y intel-media-va-driver vainfo` on yes. For an AMD GPU they
  say it isn't supported yet and use software (unless you installed AMD's VA
  driver yourself, in which case the probe decides). Other vendors: software.
- They write a drop-in, `20-vaapi.conf`, **only for `reolapse-daily`,
  `reolapse-yearly` and `reolapse-build`** (never web or capture):
  `PrivateDevices=no`, `DevicePolicy=closed`, `DeviceAllow=/dev/dri/renderD128 rw`
  and `SupplementaryGroups=` the node's group. It is removed again when the node
  disappears or you opt out.
- `REOLAPSE_HW_ENCODE=yes` installs the driver without asking
  (`curl … | REOLAPSE_HW_ENCODE=yes bash`); `REOLAPSE_HW_ENCODE=no` never asks and
  writes no GPU access. With no terminal and the variable unset, nothing is
  installed and the apt command is printed. A "no" at the prompt is remembered in
  `/opt/reolapse/.hw-encode-declined` until you pass `yes`.
- If `vainfo` cannot open the node afterwards, the script prints a firmware hint:
  on Ubuntu cloud/minimal images install `linux-firmware-intel-graphics`, on
  Debian `firmware-misc-nonfree`. It never installs firmware itself.

**Proxmox / VMs.** Pass the whole iGPU through to the guest (full PCI
passthrough). A guest with a cloud or minimal image also needs
`linux-firmware-intel-graphics`, or the GPU stays wedged and the probe fails.

#### Docker

The image already contains ffmpeg's VAAPI encoder, and on **amd64** Intel's VA
driver (about 40 MB). Nothing happens until you give the **scheduler** (the
service that encodes) the device, with the opt-in override file:

```
export REOLAPSE_RENDER_GID=$(stat -c %g /dev/dri/renderD128)
docker compose -f docker-compose.yml -f docker-compose.hwaccel.yml up -d
```

`REOLAPSE_RENDER_GID` is the group id that owns the render node; on a Synology
NAS that is the group that owns `/dev/dri/renderD128` (`videodriver` on DSM). It
is a separate file because a `devices:` entry makes compose fail on a host with
no render node. A GPU the image has no driver for (AMD, NVIDIA) fails the probe,
the log says *"no driver for this GPU (the image ships Intel's driver only)"*, and
builds are software. libva picks the driver from the GPU on its own; to force one
set `LIBVA_DRIVER_NAME` on the scheduler yourself.
