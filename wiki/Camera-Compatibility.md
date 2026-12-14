# Camera Compatibility

ReoLapse captures from **Reolink devices only**, until the non-Reolink work (RL-37) ships. The
`test-camera` tool tells you what any camera **answers to**. A pass on another brand is a data
point for that work, **not support**.

## Run test-camera

It needs a host or URL and, for most checks, a login. The password comes from an environment
variable or a prompt, never the command line.

```
export CAM_PW='the camera password'

# systemd install
/opt/reolapse/venv/bin/python camera_check.py 192.0.2.10 --user admin --password-env CAM_PW

# Docker
docker compose exec -e CAM_PW reolapse python camera_check.py 192.0.2.10 --user admin --password-env CAM_PW

# a checkout
python camera_check.py 192.0.2.10 --user admin --password-env CAM_PW
```

Give an `http(s)://` URL to probe that exact snapshot URL, or an `rtsp://` URL (no credentials in
the URL; use `--user`) to grab one frame with ffmpeg. `--camera NAME` reads the host and login of a
camera in `config/config.yaml`. Exit code: 0 = a method returned a picture, 1 = none did, 2 = bad usage.

It checks, in order: which of ports 80, 443 and 554 are open; what the camera says when asked
without a login (Basic or Digest); the Reolink `Snap` command; the snapshot URLs below; whether an
ONVIF device service answers; and an RTSP frame. A snapshot passes only when the answer is a real
JPEG with a size, not on an HTTP status.

Safety: it contacts only the host you typed, never follows redirects, sends at most 30 requests, and
**stops after 3 rejected logins** (`--max-auth-failures`) so it does not lock the account. Certificates
are not verified unless you pass `--verify-ssl` (cameras ship self-signed ones).

## Report your camera

Run it with `--report` (or `--json`) and paste the output into the
[camera report form](https://github.com/SeriesOfTubez/reolapse/issues/new?template=camera_report.yml).
Passwords are masked, and so is the host unless you pass `--show-host`. Read the paste anyway.

## Snapshot URLs it tries

Each is the vendor's published path, **not confirmed by the maintainer** on real hardware. `$USER` and
`$PW` stand for the login.

| Brand | curl equivalent | From |
| --- | --- | --- |
| Hikvision | `curl --digest -u "$USER:$PW" "http://<camera>/ISAPI/Streaming/channels/101/picture" -o snap.jpg` | Hikvision ISAPI developer guide (Streaming channels picture) |
| Dahua / Amcrest | `curl --digest -u "$USER:$PW" "http://<camera>/cgi-bin/snapshot.cgi" -o snap.jpg` | Dahua HTTP API reference and Amcrest HTTP API (snapshot) |
| Axis | `curl --digest -u "$USER:$PW" "http://<camera>/axis-cgi/jpg/image.cgi" -o snap.jpg` | Axis VAPIX documentation (JPEG image request) |
| Foscam | `curl "http://<camera>/cgi-bin/CGIProxy.fcgi?cmd=snapPicture2&usr=$USER&pwd=$PW" -o snap.jpg` | Foscam IPCamera CGI user guide (snapPicture2) |

Use `-u` with `--basic` instead of `--digest` if the camera asks for Basic. The tool picks whichever the
camera's answer says.
