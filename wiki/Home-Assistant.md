# Home Assistant (MQTT)

ReoLapse can publish its status to [Home Assistant](https://www.home-assistant.io/)
over MQTT, using MQTT discovery so the entities appear on their own. It is
**off by default**.

> **Read-only unless you turn commands on.** By default ReoLapse only publishes
> state; nothing in Home Assistant can send a command back. The only thing it
> subscribes to is Home Assistant's own birth message (`homeassistant/status`),
> so it can re-announce itself when HA restarts. [Commands](#commands-optional)
> are a separate opt-in (`mqtt.commands_enabled`).

## How it works

A background thread inside the capture service (`reolapse-capture`, or the
`capture` container) wakes every `mqtt.publish_interval_seconds` (default 30, minimum 10),
reads the files capture and the builds already write, and publishes only the
values that changed. It never touches the cameras and cannot affect capture or
video builds. If the broker is down it logs once and keeps retrying; capture is
unaffected.

Because it lives in the capture service, Home Assistant's availability means
"capture is up". If capture stops (a crash, a stopped service, a container that
is down), the broker's last-will marks ReoLapse `offline` and **all entities go
`unavailable`**. Alert on that: see [alerting when capture
stops](#alert-when-capture-stops).

## 1. Set up a broker

The simplest route is the **Mosquitto broker** add-on in Home Assistant
(Settings > Add-ons > Add-on store), then Settings > Devices & services > MQTT.
Create a Home Assistant user for ReoLapse (Settings > People > Users) and use it
as the broker username. The add-on doesn't accept anonymous clients and has no
default password: it logs clients in as Home Assistant users. Any MQTT 3.1.1
broker works.

Use your **Home Assistant machine's IP address** (or LAN hostname) as the broker
host. The add-on's own docs say `core-mosquitto`, but that name only resolves
inside Home Assistant, so a separate ReoLapse host can't reach it. ReoLapse
warns if you enter it.

## 2. Configure ReoLapse

On the Config page, open **Home Assistant (MQTT)** under App Settings, or edit
`config/config.yaml`:

```yaml
mqtt:
  enabled: true
  host: 192.168.1.20            # the broker (e.g. your Home Assistant box)
  port: 1883
  username: reolapse
  password: "${MQTT_PASSWORD}"  # the value goes in .env, never here
  base_url: http://192.168.1.21:8080   # how HA reaches THIS web UI
```

and in `.env`:

```
MQTT_PASSWORD=the-broker-password
```

If your broker needs no login, leave `password` out entirely. Referencing a
`${MQTT_PASSWORD}` that isn't set stops the app from starting, exactly like an
unset camera password.

Capture picks up changed MQTT settings (on the Config page or in
`config/config.yaml`) within a few seconds: it disconnects cleanly, publishing
`offline`, and reconnects with the new settings. A change elsewhere, such as
a weather threshold or the capture interval, leaves the connection alone.
Adding, removing or renaming a camera, or changing the time zone, also
reconnects, so Home Assistant sees the new entity list.

| Key | Meaning |
|---|---|
| `mqtt.enabled` | Master switch (default `false`) |
| `mqtt.host` / `port` | Broker address (port default `1883`) |
| `mqtt.username` / `password` | Broker login. The password is always a `${VAR}` reference |
| `mqtt.tls` | Encrypt the connection **and verify the broker's certificate**. There is deliberately no "skip verification" option |
| `mqtt.tls_ca` | Path to a CA certificate for a broker with a self-signed certificate. Blank uses the system's CAs |
| `mqtt.node_id` | Namespace for topics and entity ids (`a-z`, `0-9`, `_`, `-`). Change it to run a second ReoLapse instance against one broker |
| `mqtt.discovery_prefix` | Must match Home Assistant's discovery prefix (default `homeassistant`) |
| `mqtt.base_url` | How Home Assistant reaches this web UI, e.g. `http://192.168.1.21:8080`. Enables the **Latest frame** images and the video links in events. Leave blank to skip both |
| `mqtt.publish_interval_seconds` | How often state is checked (default `30`, minimum `10`) |
| `mqtt.client_id` | Optional MQTT client id (default `reolapse-<node_id>`) |

Everything appears under one **ReoLapse** device in Home Assistant. Removing a
camera from the config removes its entities.

## Entities

Per camera (the camera name is part of each entity's name):

| Entity | Type | Meaning |
|---|---|---|
| Last capture | sensor (timestamp) | Modified time of the camera's newest frame. Off-position (PTZ-quarantined) frames and in-flight files are ignored |
| Capture problem | binary sensor (problem) | **On** when the newest recorded capture miss is more recent than the newest frame. Attributes: `last_miss_reason`, `last_miss_at` |
| Misses today | sensor | Number of capture misses recorded today |
| Latest frame | image | The newest frame. Only created when `base_url` is set |

ReoLapse-wide:

| Entity | Type | Meaning |
|---|---|---|
| Burst active | binary sensor | **On** while a tag in `events.burst_tags` is active. Attributes: `tags`, `since` |
| Conditions | sensor | The active tags (comma-separated), or `clear`. Attributes: the reason for each tag |
| Build | sensor | `idle` or `running`; attributes carry the current detail or the last build's result |
| Video built | event | Fires when a new daily, yearly or events video appears. Event types `daily`, `yearly`, `events`; attributes `camera`, `label` and (with `base_url`) `url` |
| Disk free / Storage used | sensor (GB) | From the Storage tab's stats file. Unknown until the first nightly build (or a refresh on the Storage tab) has written it |
| Disk runway | sensor (days) | The Storage tab's runway estimate. Unknown when storage stabilises (no runway to report) |
| Next forecast event | sensor | The soonest forecast storm, wind, snow or moon event, e.g. `Thunderstorms on 2026-12-05` or `Windy on 2026-12-07`, or `none`. Refreshed at most every 30 minutes |
| ReoLapse | update | Installed vs. latest release. Informational only: there is no install button |

Notes on how some of these behave:

- **Capture problem** reflects recorded failures, not silence. A camera that
  legitimately stops outside its capture window (a daylight window, a night
  camera) does not raise it. A capture process that is *dead* records nothing,
  so this sensor stays off; use the automation below for that case.
- **Latest frame** serves the full-resolution frame from
  `GET /api/cameras/<camera>/latest.jpg`. Like the video pages, that URL needs
  no login, so reaching it is as open as reaching the rest of the web UI. See
  [Security](Security).
- **Video built** only fires for videos that appear *after* ReoLapse starts
  publishing; restarting the capture service does not replay existing videos.

## Example automations

### Alert when capture stops

If the capture service itself stops, every ReoLapse entity goes `unavailable`
(the broker's last-will); alert on that, for example with a state trigger on
`unavailable` for a few minutes. The automation below covers the other case: a
capture process that is alive but not getting frames (camera offline, network).
It fires when a camera hasn't produced a frame for 30 minutes. Adjust the entity
id to your camera, and the threshold to your capture interval and window (a
camera on a daylight window stops overnight, so add a time condition or limit
it to the hours it should be running).

```yaml
automation:
  - alias: "ReoLapse: front-yard stopped capturing"
    triggers:
      - trigger: template
        value_template: >
          {% set last = states('sensor.reolapse_front_yard_last_capture') %}
          {{ last not in ['unknown', 'unavailable']
             and (now() - as_datetime(last)).total_seconds() > 30 * 60 }}
    conditions:
      - condition: time
        after: "06:00:00"
        before: "20:00:00"
    actions:
      - action: notify.notify
        data:
          title: "ReoLapse"
          message: "front-yard hasn't captured a frame in over 30 minutes."
```

When capture stops or loses its connection, the broker publishes `offline` as
the availability status (the last-will), so the entities show as `unavailable`.

### Video built: notify your phone

```yaml
automation:
  - alias: "ReoLapse: video built"
    triggers:
      - trigger: state
        entity_id: event.reolapse_video_built
    conditions:
      - condition: template
        value_template: "{{ trigger.to_state.attributes.event_type is defined }}"
    actions:
      - action: notify.mobile_app_your_phone
        data:
          title: "New {{ trigger.to_state.attributes.event_type }} timelapse"
          message: >
            {{ trigger.to_state.attributes.camera }}:
            {{ trigger.to_state.attributes.label }}
          data:
            url: "{{ trigger.to_state.attributes.url | default('') }}"
```

(The `url` attribute exists only when `mqtt.base_url` is set.)

## Commands (optional)

Off by default. Set `mqtt.commands_enabled: true` (Config, Home Assistant) and ReoLapse also
subscribes to exactly these topics, nothing wider:

| Topic | Payload | What it does |
|---|---|---|
| `reolapse/<node_id>/cmd/event` | `{"minutes": 10, "camera": "all", "tag": "storm", "reason": "lightning 8 km"}` | Starts an on-demand event. `camera` is `all` or a camera name or slug (a named camera takes part even with Events off, see `control.manual_event_overrides_opt_out`); `tag` is `manual` (default) or a weather tag that gets a clip (`storm`, `wind`, `snow`), anything else is refused as "unknown tag"; a camera already in an event is refused ("event already active"); `minutes` is a whole number (longer than `control.manual_event_max_minutes` is shortened, and the result says so); every key is optional |
| `reolapse/<node_id>/cmd/event_stop` | `{}`, empty, or `{"id": "..."}` | Stops all on-demand events, or one |
| `reolapse/<node_id>/cmd/build` | `{}` or `{"camera": "front-yard"}` | Starts today's daily build (refused while another build is running) |
| `reolapse/<node_id>/<camera slug>/cmd/pause` | `ON` / `OFF` | Pauses or resumes that camera |

Every command is checked before it does anything. Retained messages are ignored; a
payload over 512 bytes, one that is not UTF-8 or JSON, an unknown key, minutes that are
not a whole number above zero, or an unknown camera is rejected. At most
`mqtt.command_rate_per_minute` (default 20) messages are handled per minute. After each
command ReoLapse publishes (not retained) `{"command", "ok", "message", "id"?, "clamped"?,
"skipped"?}` to `reolapse/<node_id>/cmd/result`; `message` is a fixed phrase.

With commands on, Home Assistant also gets, per camera, a **<camera> capture paused** switch, and a
**Start on-demand event** button (all cameras, default length, `manual` tag), a **Stop on-demand events** button, a
**Build now** button and an **On-demand event active** sensor (attributes: cameras, tags, until, source).
**Burst active** is also on during an on-demand event; it is one switch for the whole system, not per camera. For a length or note, publish to
`cmd/event` from an automation:

```yaml
action: mqtt.publish
data:
  topic: reolapse/reolapse/cmd/event
  payload: '{"minutes": 10, "camera": "all", "reason": "lightning 8 km"}'
```

Anyone who can publish to those topics can use them, so protect them with the broker's
own login and ACLs: see [Security](Security#mqtt-commands).

## Topics

Everything ReoLapse publishes lives under `reolapse/<node_id>/` and is retained
(except the event). `reolapse/<node_id>/status` is `online`/`offline` and is also
the MQTT last-will, so Home Assistant marks the entities unavailable if the web
service dies. Discovery configs are at
`<discovery_prefix>/<component>/<node_id>/<object_id>/config`.

If you use broker ACLs, ReoLapse needs publish on `reolapse/<node_id>/#` and
`<discovery_prefix>/#`, and read on `<discovery_prefix>/status` (and, with commands on,
on the command topics above).
