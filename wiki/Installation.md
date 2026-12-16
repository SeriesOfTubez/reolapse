# Installation

> **Running this in a VM?** Make sure the hypervisor exposes at least the
> x86-64-v2 CPU baseline to the guest — see
> [Requirements](https://github.com/SeriesOfTubez/reolapse#requirements).
> Proxmox's default CPU type doesn't; `host` or `x86-64-v3` does.

## Docker

```bash
git clone https://github.com/SeriesOfTubez/reolapse.git
cd reolapse

mkdir -p config && cp config.example.yaml config/config.yaml   # edit: cameras, location, options
cp .env.example .env                 # set REOLINK_PASSWORD

docker compose pull && docker compose up -d   # runs the latest release image
```

This pulls a pre-built multi-arch image (amd64 + arm64, so it works on a
Raspberry Pi) from `ghcr.io/seriesoftubez/reolapse`. `REOLAPSE_TAG` selects
which: `latest` (newest release, default), a pinned version like `0.2.0`, or
`edge` (latest development code from `main`) — e.g.
`REOLAPSE_TAG=edge docker compose pull && docker compose up -d`. Or **build
from source** instead, handy for local changes or unreleased code:

```bash
docker compose up -d --build
```

Open <http://localhost:8080>. Three services start: `capture` (continuous),
`scheduler` (nightly/weekly builds), and `web`. Keep `storage.root: ./data` in
`config/config.yaml` so data lands on the Docker volume. (The config is mounted as a directory, so replacing the file on the host can't break the mount.) To upgrade later, see
[Upgrading](#upgrading) below.

## Install on a Linux VM (systemd)

### Easy install (one command)

For a Debian/Ubuntu host with systemd. Installs the system packages, clones into
`/opt/reolapse`, sets up the virtualenv, creates a dedicated no-login
**`reolapse`** system user, installs and enables the sandboxed systemd units
(running as that user, not as you), enables the path unit behind the Config
page's Restart button, and starts the web UI. No sudo rule is installed:

```bash
curl -fsSL https://raw.githubusercontent.com/SeriesOfTubez/reolapse/main/install.sh | bash
```

Piping a script into your shell means running it unread — reasonable to look
first (a good habit for any `curl | bash`):

```bash
curl -fsSL https://raw.githubusercontent.com/SeriesOfTubez/reolapse/main/install.sh -o install.sh
less install.sh
bash install.sh
```

By default it installs the **latest stable release**; run interactively it asks
whether you'd rather have `main` (latest development code). Run it as a normal
user with sudo — **not** as root. It deliberately stops short of capturing: you
still fill in `config/config.yaml` and `.env` (or use the web UI's Config tab), then
`sudo systemctl start reolapse-capture.service` — the script prints the exact
next steps.

Env-var options: `REOLAPSE_DIR=` (install location), `REOLAPSE_REF=` (a tag or
`main` to skip the prompt — e.g. `REOLAPSE_REF=main` for dev code, or
`REOLAPSE_REF=v0.1.0` to pin a release), `REOLAPSE_YES=1` (non-interactive,
takes the stable default), `REOLAPSE_USER=` (service account name, default
`reolapse`), `REOLAPSE_HW_ENCODE=yes|no` (GPU video encoding on an Intel GPU:
`yes` installs the Intel driver without asking, `no` never asks; see
[Hardware encoding](Storage-and-Performance#hardware-encoding-vaapi); for example
`curl … | REOLAPSE_HW_ENCODE=yes bash`).

**Who owns what.** You (the account that ran the script) own the code and the
venv, so a compromised service can't rewrite them. `config/` is `you:reolapse` mode `2750`, and `config/config.yaml` and
`config/config.yaml.bak` are `you:reolapse` mode `0660` (you edit them; the Config page
saves through the group), `.env` is `you:reolapse` mode `0640` (the service
reads it, never writes it), and the storage root (default `/opt/reolapse/data`)
is `reolapse:reolapse`. Edit `config/config.yaml` and `.env` as yourself, no sudo
needed. If you run a build or capture by hand, do it as the service user
(`sudo -u reolapse /opt/reolapse/venv/bin/python /opt/reolapse/build_timelapse.py daily`)
so you don't leave files in `data/` it can't overwrite; the next upgrade also
repairs ownership.

**Why the config has its own directory.** The web service runs in a sandbox
where everything is read-only except the paths it needs. Before 0.8.0 that
meant the single file `config.yaml`, and replacing the file (an editor,
`sed -i`, `mv`) cut the permission off, so Config page saves failed with
"Read-only file system". Granting the `config/` directory survives a replace.
Mode `2750` means the web service still can't create new files in it, and it
can't write the code or anything outside `config/` and the storage root.

Only one build runs at a time. If a build is already running, a manual
`build_timelapse.py` run exits with code `75` ("try again later") and names the
running build. Add `--wait` to make it wait for the running build instead (up to
`storage.build_lock_wait_minutes`).

### Manual install

```bash
sudo mkdir -p /opt/reolapse && sudo chown "$USER" /opt/reolapse
git clone https://github.com/SeriesOfTubez/reolapse.git /opt/reolapse
cd /opt/reolapse

sudo apt install -y ffmpeg
python3 -m venv venv && venv/bin/pip install -r requirements.txt

mkdir -p config && cp config.example.yaml config/config.yaml   # edit for your setup
cp .env.example .env                  # set REOLINK_PASSWORD
```

**What you must configure** before the services will work:

1. **`config/config.yaml`**: your cameras (host/channel/name), and optionally location
   and capture settings. See the
   [Configuration Reference](Configuration-Reference) for every field.
2. **`.env`** — set `REOLINK_PASSWORD` (and any extra `REOLINK_PASSWORD_*`) to
   your real camera/NVR password(s). `config/config.yaml` only ever references these by
   name, never the literal value.

Test one capture before wiring up the services (`venv/bin/python capture.py -v` —
a JPEG should appear under `data/snapshots/…`).

**Then create the service user and set ownership.** The services run as a
dedicated no-login `reolapse` user, never as you. You keep owning the code; the
service user owns only the data and shares the config files in `config/`:

```bash
sudo groupadd --system reolapse
sudo useradd --system --gid reolapse --no-create-home --home-dir /nonexistent \
     --shell /usr/sbin/nologin reolapse

cp config/config.yaml config/config.yaml.bak        # so the Config page never creates files here
sudo chown "$(id -un):reolapse" config config/config.yaml config/config.yaml.bak .env
sudo chmod 2750 config                              # the web app can't create files in it
sudo chmod 660 config/config.yaml config/config.yaml.bak   # you edit; the web app saves via the group
sudo chmod 640 .env                                 # the service reads it, never writes it
sudo mkdir -p data && sudo chown -R reolapse:reolapse data
chmod -R o+rX venv *.py webapp deploy               # the service must be able to read the code
```

(If `storage.root` points outside `/opt/reolapse/data`, create that directory
owned by `reolapse:reolapse` too, and see "Storage outside the install
directory" below.)

**Then install the units.** They ship with a `User=ubuntu` placeholder (kept
for upgrades from older versions) and `/opt/reolapse`. Set the user to the
service account, and fix the paths only if you installed somewhere else:

```bash
sed -i "s|^User=ubuntu$|User=reolapse|" deploy/*.service
# sed -i "s|/opt/reolapse|/your/install/path|g" deploy/*.service
# Also point the restart unit at your systemctl, if it isn't /usr/bin/systemctl:
# sed -i "s|^ExecStart=/usr/bin/systemctl |ExecStart=$(command -v systemctl) |" deploy/reolapse-restart.service
```

Now install and enable them (the `.path` unit is what makes the Config page's
Restart button work — see below):

```bash
sudo cp deploy/*.service deploy/*.timer deploy/*.path /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now reolapse-restart.path reolapse-capture.service \
     reolapse-web.service reolapse-daily.timer reolapse-yearly.timer
```

Finally, make sure ReoLapse knows your timezone so capture days line up with
your local midnight: either set `capture.timezone` (an IANA name like
`America/Chicago`), leave it blank to auto-detect from your `events.zip` /
latitude-longitude, or set the host clock (`sudo timedatectl set-timezone …`).
The config option is the most reliable — it doesn't depend on the host clock
being right.

**The Config page's Restart button needs no sudo.** The web service writes a
timestamp to `/run/reolapse/restart`; the root-owned `reolapse-restart.path`
unit notices and runs `reolapse-restart.service`, which restarts the capture and
web services (limited to 5 restarts per 5 minutes). The web app has no sudo and
no polkit rule; all it can do is ring that doorbell. If `/run/reolapse` is
missing, the button says so: the units from `install.sh` / `upgrade.sh` (or the
steps above) are what create it.

If the button is pressed more than 5 times in 5 minutes, systemd stops watching
for it, and the page reports that capture may not have restarted. To re-arm it:

```bash
sudo systemctl reset-failed reolapse-restart.service reolapse-restart.path
sudo systemctl start reolapse-restart.path
```

### The web server and its state file

The web service runs under Gunicorn (2 worker processes by default; see
`webapp.workers` / `webapp.threads` in the [Configuration Reference](Configuration-Reference)).
Login sessions and the failed-login count live in `/var/lib/reolapse/web-state.sqlite3`,
which systemd creates for the service user (`StateDirectory=reolapse`, mode
0700), so upgrades need nothing extra and the file stays on local disk even if
`storage.root` is a network share. It is read at startup: it doesn't move if
you change `storage.root` on the Config page. Under Docker it sits in the data
volume, and the `web` service runs `gunicorn -c webapp/gunicorn.conf.py`.
`python webapp/app.py` still starts a single-process development server.

### Storage outside the install directory

The services run in a systemd sandbox that can only write to
`/opt/reolapse/data` and `/opt/reolapse/config/` (the web service);
anything else is read-only to them. If `storage.root` in `config/config.yaml` points
elsewhere (another disk, an NFS mount, a path under `/home`), **re-run
`upgrade.sh`** (with the same `REOLAPSE_REF` you installed with): it reads
`storage.root`, creates the directory owned by `reolapse`, and writes a
`/etc/systemd/system/reolapse-<service>.service.d/10-storage.conf` drop-in
allowing that path (plus `ProtectHome=read-only` when it is under `/home`). If
you skip this, capture refuses to start and logs an error naming the path and
the user; the web app keeps running so you can fix the setting from the Config
page. A manual install does the same by hand:

```bash
sudo mkdir -p /srv/timelapse && sudo chown reolapse:reolapse /srv/timelapse
sudo systemctl edit reolapse-capture.service   # repeat for -web, -daily and -yearly
#   [Service]
#   ReadWritePaths=/srv/timelapse
```

## Upgrading

Upgrades only change code. Your `config/config.yaml`, `.env`, and `data/` are
gitignored (Linux) or on a named volume (Docker), so history and settings are
never touched. (On Linux, the first upgrade from a version before the
dedicated service user also changes file *ownership* and the units; see
"Migrating" below.)

**After an upgrade** the web page shows a "What's new" banner for 14 days, with
the release's upgrade notes and a link to the full changelog. Dismiss it with ×
and that browser won't show it again for that version. `webapp.whats_new_days`
changes the 14 days, and `0` turns the banner off. A fresh install doesn't show
it.

**Linux (installed with `install.sh`):**

```bash
curl -fsSL https://raw.githubusercontent.com/SeriesOfTubez/reolapse/main/upgrade.sh | bash
```

…or `bash upgrade.sh` from your install dir. It fetches the latest release,
reinstalls dependencies, refreshes the systemd units, and restarts the
services. Pin a version with `REOLAPSE_REF=v0.2.0`, or track the tip of `main`
with `REOLAPSE_REF=main`.

**Migrating from an install that ran as your own user.** The same command
migrates automatically: it creates the `reolapse` user, makes you the owner of
the code, moves an older `config.yaml` (and `.bak`) into `config/`, sets `config/`, `.env` and `data` ownership as above, rewrites the
units to run as `reolapse` with the sandbox, enables the restart path unit, and
removes the old `/etc/sudoers.d/reolapse` rule. It prints each change (and
`ok:` lines for what was already done), so a second run changes nothing but the
restart. Data ownership is changed with a targeted `find … chown` that only
touches files not already owned by `reolapse`, and the capture and web services
are stopped while it happens. **Downgrading afterwards** to 0.6.x needs the
files handed back first:

```bash
sudo chown -R "$(id -un):$(id -gn)" /opt/reolapse/data /opt/reolapse/config /opt/reolapse/.env
```

(use your storage root instead of `/opt/reolapse/data` if it lives elsewhere).
After changing `storage.root`, re-run `upgrade.sh` — see "Storage outside the
install directory" above.

**Docker:**

```bash
cd /path/to/reolapse
git pull                                # refresh compose file + docs
docker compose pull && docker compose up -d   # or: up -d --build to build from source
```

The `data` volume survives across both. (`git pull` just updates the compose
file; the actual app comes from the pulled image or a local build.)

Releases are tagged and listed on the
[Releases page](https://github.com/SeriesOfTubez/reolapse/releases). The running
version appears in the web UI header and in the capture/web service logs.
