# Security

- **There is no authentication.** The web UI has no login, no access control,
  nothing — anyone who can reach port 8080 can browse and download every
  video. **ReoLapse is a private, LAN-only tool. Do not port-forward it or
  otherwise expose it to the internet.** If you need remote access, put it on
  a VPN (Tailscale, WireGuard) or behind a reverse proxy that adds its own
  auth and TLS — don't rely on ReoLapse itself for either. This was a
  deliberate design choice, not an oversight: ReoLapse was built to run on
  your home network, so authentication was not a priority for MVP release.
  It may get added later if there's enough demand — open an issue if that's
  you.
- **The Config page can write `config/config.yaml` and scan your network, so the
  no-auth warning above applies twice over.** Anyone who can reach the app
  can reconfigure your cameras or trigger a network scan; on an open install
  the LAN-only posture is what protects this, not anything in the app itself.
  The write endpoint does reject literal passwords (only `${VAR}` references
  are accepted) and validates structure before touching the file, and its
  `Content-Type: application/json` requirement means a plain cross-origin
  `<form>` POST from some other site can't trigger it — but a malicious page
  making a same-network JSON `fetch()` still could, same as it could hit any
  other unauthenticated route here.
- **Optional Config-page passcode.** You can put a single passcode (no
  username) in front of the Config page and its write/scan endpoints
  (`/api/config`, `/api/discover`, `/api/discover/identify`, `/api/restart`,
  `POST /api/build`, `DELETE /api/videos/...`) while video browsing stays open
  for casual LAN viewing. It's **opt-in**:
  set it from the Config page itself under **Config page access** (or remove
  it there later). Details:
  - The passcode is stored only as a **salted scrypt hash** in `config/config.yaml`
    (`webapp.config_passcode_hash`) — never in the clear, and never sent to
    the browser. A hash is safe to keep there because, unlike a camera
    password, it never needs to be reversed.
  - A successful login sets an `HttpOnly`, `SameSite=Lax` session cookie
    (server-side token, 12-hour expiry by default, `webapp.session_hours`).
    `SameSite=Lax` keeps the cookie off cross-site POST/`fetch`, so a malicious
    off-origin page can't ride your session to the write endpoints. Changing
    or clearing the passcode logs every session out; restarting the web
    service does not.
  - Sessions and the failed-login count are kept in a small SQLite file,
    `web-state.sqlite3`, so all web workers share them: `/var/lib/reolapse/`
    on a systemd install (created by systemd for the service user, mode 0600,
    local disk), or the data volume under Docker. It holds only a SHA-256 hash
    of each session token (a copy of the file can't be turned into a working
    cookie) and the timestamps of recent failed logins. If it can't be opened,
    logins return a 503 and protected pages stay locked rather than opening
    up. With no passcode set the file isn't used.
  - There's a modest failed-login throttle. This is a convenience gate for a
    trusted LAN, **not** a substitute for the VPN/reverse-proxy guidance
    above — the cookie rides over plain HTTP since ReoLapse serves no TLS.
- **Deleting a video is gated the same way.** With no passcode set, anyone
  on the LAN can delete a video from the player — but that's the same
  exposure as being able to rewrite `config/config.yaml` and restart services,
  which they already have on an open install.
- **Starting a build is gated the same way**, and is worth gating for a
  different reason than the others: an encode will saturate the host's CPU for
  the better part of an hour and write hundreds of MB. On an open install
  anyone on the LAN can trigger that. Only one build runs at a time, so it
  cannot be stacked up, but a passcode is the right answer if that matters to
  you.
- **The services run as a dedicated, sandboxed `reolapse` user.** On a systemd
  install, `install.sh`/`upgrade.sh` create a no-login system user (`reolapse`,
  no home, no shell) and run capture, the web app and the nightly builds as it,
  not as the account that installed them, and **no sudo rule exists** for it.
  Code execution inside the web app therefore yields a user that can read the
  code and write only its own data (and its config directory, `config/`),
  rather than root via a `NOPASSWD` admin account. What that looks like:
  - *Ownership:* you own the code and venv (the service can read but not
    change them); `config/` is `you:reolapse` `2750`, and `config/config.yaml` and `config/config.yaml.bak` are `you:reolapse` `0660`;
    `.env` is `you:reolapse` `0640` (read by the service, never written); the
    storage root is `reolapse:reolapse`.
  - *Sandbox (systemd):* `NoNewPrivileges`, no capabilities, `ProtectSystem=strict`
    (everything read-only except the paths below), `ProtectHome`, private `/tmp`
    and devices, no kernel/clock/hostname/cgroup changes, no new namespaces,
    `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`, and
    `SystemCallFilter=@system-service`. Writable paths: the storage root, plus
    the `config/` directory for the web service only (a directory, so replacing the file can't detach it). Check the result
    with `systemd-analyze security reolapse-web.service`.
  - *Restart button without sudo:* the web service writes
    `/run/reolapse/restart`; the root-owned `reolapse-restart.path` unit watches
    it and starts `reolapse-restart.service`, which only runs
    `systemctl restart reolapse-capture.service reolapse-web.service` (rate
    limited to 5 per 5 minutes, itself sandboxed). The web app has no way to run
    anything else as root.
  - *Editing config as the admin:* `config/config.yaml` and `.env` are owned by you, so
    editing them needs no sudo. Run manual captures/builds as
    `sudo -u reolapse …` to keep file ownership right.
  - *Changing `storage.root`:* the sandbox only allows the storage path it was
    set up with, so re-run `upgrade.sh` (same `REOLAPSE_REF`) after changing it;
    otherwise capture refuses to start (logging the path and user), and the
    web app logs the same error but keeps running so you can fix the setting.
  - *Docker* is unchanged: the image already runs as an unprivileged user.
- Credentials live in `.env` (gitignored), never in `config/config.yaml`.
- **The latest-frame image is open, like the videos.**
  `/api/cameras/<camera>/latest.jpg` (used by the optional
  [Home Assistant integration](Home-Assistant)) is not behind the Config-page
  passcode, so anyone who can reach the web UI can fetch the newest frame of a
  configured camera at full resolution. Only configured camera names resolve.
  The MQTT broker password is a `${MQTT_PASSWORD}` reference in `.env`, is never
  published, and TLS to the broker always verifies its certificate.
- Prefer a **dedicated, least-privilege** camera/NVR account for ReoLapse. The
  Snap API passes credentials as URL parameters, so avoid `&`, `#`, `%` in that
  password.
- The bundled Flask server is a dev-grade WSGI server — fine for a trusted
  LAN, not a hardened production server.

## MQTT commands

Off by default (`mqtt.commands_enabled: false`). Turning them on means anything that can
publish to your broker on the command topics can:

- start an on-demand event (`reolapse/<node_id>/cmd/event`) or stop one (`cmd/event_stop`);
- pause or resume a camera (`reolapse/<node_id>/<camera slug>/cmd/pause`);
- start today's daily build (`cmd/build`).

It cannot change `config/config.yaml`, read anything, or reach anything but those four topics:
no wildcard is subscribed. Each message is validated (size, UTF-8, JSON shape, unknown
keys, whole-number minutes, exact camera names), retained messages are ignored, and at
most `mqtt.command_rate_per_minute` are handled per minute. Lengths are always capped at
`control.manual_event_max_minutes`, and at most `control.manual_event_max_active` events
run at once. That limits the damage, not who can ask: **the broker's own login and ACLs are
the real protection.** Example Mosquitto ACL lines (user names are yours to choose):

```
# Home Assistant may send commands
user homeassistant
topic write reolapse/+/cmd/#
topic write reolapse/+/+/cmd/#

# ReoLapse may receive them, and publishes its own state
user reolapse
topic read reolapse/+/cmd/#
topic read reolapse/+/+/cmd/#
topic readwrite reolapse/#
topic readwrite homeassistant/#
```

The web routes that start or stop an on-demand event or pause a camera need the Config-page
passcode when one is set, like Build.

## Verifying the container image

Every image published from 0.7.0 on is signed with [cosign](https://github.com/sigstore/cosign)
and carries a build-provenance attestation and an SBOM attestation, so you can
check that it came from this repository's `publish-image.yml` workflow and
wasn't swapped afterwards. Images from earlier releases aren't signed.

Verify the signature with cosign v3 or later (replace `0.8.0` with the version you run).
Older cosign releases can't read the newer signature format and report the image as
unsigned even when it is signed:

```
cosign verify ghcr.io/seriesoftubez/reolapse:0.8.0 \
  --certificate-identity-regexp '^https://github\.com/SeriesOfTubez/reolapse/\.github/workflows/publish-image\.yml@refs/tags/v.*$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Verify the build provenance with the GitHub CLI:

```
gh attestation verify oci://ghcr.io/seriesoftubez/reolapse:0.8.0 --repo SeriesOfTubez/reolapse
```

Both commands print an error and exit non-zero if the image doesn't check out.
The `:edge` image is signed and attested too, but by a run on `main`, so the
cosign command above (which only accepts release tags) won't match it.

Test images (`:0.8.0-rc.1` and similar) are published by hand from a
`release/*` branch for testers before a release. They are signed and attested
the same way, by a run on that branch, so the identity names the branch.
They are for testing only; run a release for anything you rely on.

```
cosign verify ghcr.io/seriesoftubez/reolapse:0.8.0-rc.1 \
  --certificate-identity-regexp '^https://github\.com/SeriesOfTubez/reolapse/\.github/workflows/publish-image\.yml@refs/heads/release/.*$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```
