# Security

## Reporting a problem

Please report privately: on this repository's **Security** tab, choose **Report a
vulnerability** (GitHub's private vulnerability reporting). Don't open a public issue
for anything below.

Worth a private report:

- **A way past the web UI's login.** Reaching the Config page or its write
  endpoints (saving the config, starting a build, deleting a video, restarting
  services, scanning the network) without the passcode when one is set, or getting
  around the failed-login lockout.
- **A way to read or write files outside the data and video folders** through the
  web UI, for example by a crafted camera name, video type or file name.
- **A way to make the app run commands you chose.** The app starts `ffmpeg` and its
  own build script with an argument list, never through a shell, and restarts its
  services only by touching a trigger file that a root-owned systemd path unit acts on
  (the app has no sudo). A value in `config/config.yaml` or from
  the Config page that reaches those commands as anything but plain data counts.
- **A way to expose camera, NVR or MQTT credentials**, through the web UI, the
  config API or the logs.
- **Tampering with the published container image or a release**: an image whose
  signature or attestation doesn't verify (see the Security page of the wiki for
  how to check), or a release that doesn't match its tag.

ReoLapse is built for a trusted home network: with no passcode set, the web UI is open
to anyone who can reach it, and that is documented, not a vulnerability. The Security
page of the wiki lists what is and isn't protected.

A bug with no security effect is an ordinary issue.

## What to expect

This is a one-person project. Reports are read, and a fix or an answer follows as soon
as time allows; there is no bounty. Fixes ship as a new release, and the release notes
say what was fixed once users have had the chance to update.

## Supported versions

Only the newest release.
