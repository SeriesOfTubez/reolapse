# ReoLapse Wiki

Deep-reference docs for ReoLapse. Start with the [README](https://github.com/SeriesOfTubez/reolapse#readme) for an overview, screenshots, features, and the Docker quick start — this wiki covers everything past that.

## Pages

- **[Installation](Installation)** — Linux VM (systemd) install (easy + manual), Docker reference, and upgrading
- **[Configuration Reference](Configuration-Reference)** — every `config/config.yaml` field, plus the Config page & network discovery
- **[Weather & Storm Detection](Weather-and-Storm-Detection)** — storm bursts, how storms are detected, surviving API outages, event frames in the daily video
- **[Lunar & Season Tagging](Lunar-and-Season-Tagging)** — moon events and astronomical season tags
- **[Forecast Tab](Forecast-Tab)** — the 10-day storm/snow/moon forecast
- **[PTZ & Night Capture](PTZ-and-Night-Capture)** — PTZ quarantine, IR/night handling, per-camera schedules
- **[Camera Availability & On-Demand Builds](Camera-Availability)** — the Capture health tab: capture coverage, outage gaps and reasons, and building or rebuilding a day
- **[Storage & Performance](Storage-and-Performance)** — disk sizing, memory sizing, retention math, build times, deleting videos
- **[Home Assistant (MQTT)](Home-Assistant)** — publish camera, burst, build, disk and update status to Home Assistant over MQTT (optional commands: start an on-demand event, pause, build)
- **[Camera Compatibility](Camera-Compatibility)** — the `test-camera` tool: check what any camera answers to, and report it
- **[Security](Security)** — the auth model, the Config-page passcode, and what's *not* protected
