"""Structural validation of config.yaml, shared by the web app (before it
saves) and capture (before it adopts a hand-edited file). Pure functions: no
Flask, no I/O, so capture can import it without pulling in the web stack.
"""

import re

import control
from common import (BUILD_HISTORY_DAYS, BUILD_LOCK_WAIT_MINUTES, DAILY_MAX_MISMATCHED,
                    DEFAULT_EVENT_MIN_SECONDS,
                    DAILY_RETRY_ATTEMPTS, DAILY_RETRY_PER_NIGHT, SPRITE_DETAILS, VIDEO_ENCODERS,
                    WEBAPP_SETTINGS, YEARLY_MISMATCH_MODES, build_history_days_valid,
                    build_lock_wait_minutes_valid, daily_max_mismatched_valid,
                    daily_retry_attempts_valid, daily_retry_per_night_valid, tzinfo_for,
                    vaapi_device_valid, webapp_setting_valid)

ENV_VAR_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
CAMERA_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
MQTT_SLUG_RE = re.compile(r"^[a-z0-9_-]+$")

# Selectable accent colours: name -> hex. The CSS carries the full palette
# (webapp/static/css/app.css, one [data-accent="<name>"] block each); this
# table names the valid choices and a test keeps the hexes in step. An accent
# is only offered if its OKLCH hue sits at least 25 degrees from every
# semantic colour (danger/warning/success/info), so an accent can never be
# mistaken for a status.
ACCENT_COLORS = {
    "rose":      "#ee79a1",
    "tangerine": "#f0954c",
    "lime":      "#aace59",
    "teal":      "#39c9bc",
    "blue":      "#5b9cf5",
    "indigo":    "#7c8cf8",
    "violet":    "#a78bfa",
    "orchid":    "#d68be8",
    "graphite":  "#c9ccd3",  # neutral: no hue, so never read as a status
}
# Names from before the palette changed. A config.yaml that still says
# "amber" keeps loading and validating; it is shown (and served) as the
# mapped colour, and the next save from the Config page writes the new name.
LEGACY_ACCENTS = {   # each old name -> the current accent nearest in hue
    "purple": "violet",
    "amber": "tangerine",
    "red": "tangerine",
    "yellow": "lime",
    "green": "teal",
}

REQUIRED_SECTIONS = ("capture", "storage", "daily_video", "yearly")

# Keep in sync with capture.py's MIN_INTERVAL_SECONDS — the floor on poll rate.
MIN_INTERVAL_SECONDS = 10

# Keep in sync with forecast.py's MAX_FORECAST_DAYS — Open-Meteo's ceiling.
MAX_FORECAST_DAYS = 10

# Keep in sync with mqtt_publisher.COMMAND_RATE_MAX.
COMMAND_RATE_MAX = 600


def validate_config(cfg):
    """Light structural validation before writing config.yaml. Not a full
    schema check — just enough to catch the mistakes that would otherwise
    break capture/build silently or, worse, leak a real secret into the file.
    """
    problems = []
    if not isinstance(cfg, dict):
        return ["top level must be a mapping"]

    cameras = cfg.get("cameras")
    if not isinstance(cameras, list):
        problems.append("cameras must be a list")
    else:
        seen_names = set()
        for i, cam in enumerate(cameras):
            if not isinstance(cam, dict):
                problems.append(f"cameras[{i}] must be a mapping")
                continue
            for key in ("name", "host", "channel", "username", "password"):
                if not cam.get(key) and cam.get(key) != 0:
                    problems.append(f"cameras[{i}] missing '{key}'")
            name = str(cam.get("name", ""))
            if name and not CAMERA_NAME_RE.match(name):
                problems.append(f"cameras[{i}].name {name!r} must be letters/digits/dashes only")
            if name in seen_names:
                problems.append(f"cameras[{i}].name {name!r} is used more than once")
            seen_names.add(name)
            pw = str(cam.get("password", ""))
            if pw and not ENV_VAR_RE.match(pw):
                problems.append(
                    f"cameras[{i}].password must reference an environment variable "
                    f"like \"${{VAR_NAME}}\" (never a literal secret) — set the real "
                    f"value in .env. Got: {pw!r}"
                )
            cam_dl = cam.get("daylight_window")
            if cam_dl is not None and not isinstance(cam_dl, dict):
                problems.append(f"cameras[{i}].daylight_window must be a mapping")
            elif cam_dl:
                mode = cam_dl.get("mode")
                if mode is not None and str(mode).strip().lower() not in ("day", "night"):
                    problems.append(f'cameras[{i}].daylight_window.mode must be "day" or "night"')
            cam_interval = cam.get("interval_seconds")
            if cam_interval is not None:
                if isinstance(cam_interval, bool) or not isinstance(cam_interval, (int, float)):
                    problems.append(f"cameras[{i}].interval_seconds must be a number")
                elif cam_interval < MIN_INTERVAL_SECONDS:
                    problems.append(
                        f"cameras[{i}].interval_seconds must be at least {MIN_INTERVAL_SECONDS} "
                        "(faster polling risks overloading the camera/NVR)")
            cam_events = cam.get("events_enabled")
            if cam_events is not None and not isinstance(cam_events, bool):
                problems.append(f"cameras[{i}].events_enabled must be true or false")
            cam_incl = cam.get("include_events_in_daily")
            if cam_incl is not None and not isinstance(cam_incl, bool):
                problems.append(f"cameras[{i}].include_events_in_daily must be true or false")

    for section in REQUIRED_SECTIONS:
        if not isinstance(cfg.get(section), dict):
            problems.append(f"missing or invalid '{section}' section")

    accent = (cfg.get("webapp") or {}).get("accent_color")
    if accent and accent not in ACCENT_COLORS and accent not in LEGACY_ACCENTS:
        problems.append(f"webapp.accent_color {accent!r} must be one of {sorted(ACCENT_COLORS)}")

    include_events = (cfg.get("daily_video") or {}).get("include_events")
    if include_events is not None and not isinstance(include_events, bool):
        problems.append("daily_video.include_events must be true or false")

    web = cfg.get("webapp")
    if isinstance(web, dict):
        for key, (_default, lo, hi) in WEBAPP_SETTINGS.items():
            if key in web and not webapp_setting_valid(key, web[key]):
                problems.append(f"webapp.{key} must be a whole number between {lo} and {hi}")
        # The storage tile's warning tone must come before the disk-full banner.
        # Compared as they will apply: an unset key counts as its default, so a
        # lone attention_disk_pct: 70 (warn still 80) is caught here instead of
        # the page quietly falling back to the defaults. A present-but-invalid
        # value already has its own range problem above; no cross-check on top.
        pair = []
        for key in ("attention_disk_warn_pct", "attention_disk_pct"):
            value = web.get(key, WEBAPP_SETTINGS[key][0])
            pair.append(value if webapp_setting_valid(key, value) else None)
        if None not in pair and pair[0] >= pair[1]:
            problems.append(
                f"webapp.attention_disk_warn_pct ({pair[0]}) must be lower than "
                f"webapp.attention_disk_pct ({pair[1]}); an unset one counts as its default")

    autoplay = (web or {}).get("autoplay") if isinstance(web, dict) else None
    if autoplay is not None and not isinstance(autoplay, bool):
        problems.append("webapp.autoplay must be true or false")

    pw_hash = (cfg.get("webapp") or {}).get("config_passcode_hash")
    if pw_hash is not None and not isinstance(pw_hash, str):
        problems.append("webapp.config_passcode_hash must be a string (set it via the Config page, not by hand)")

    dl_mode = ((cfg.get("capture") or {}).get("daylight_window") or {}).get("mode")
    if dl_mode is not None and str(dl_mode).strip().lower() not in ("day", "night"):
        problems.append('capture.daylight_window.mode must be "day" or "night"')

    tzname = (cfg.get("capture") or {}).get("timezone")
    if tzname and tzinfo_for(tzname) is None:
        problems.append(f"capture.timezone {tzname!r} is not a valid IANA time zone "
                        '(e.g. "America/Chicago") — leave it blank to auto-detect')

    # Storm-detection thresholds: any non-negative number. A bad value here
    # would otherwise fail open (fall back to the default) and quietly not do
    # what the user asked.
    for key in ("storm_cape_min", "storm_precip_mm", "storm_gust_kmh",
                "wind_gust_kmh", "stale_grace_minutes", "forecast_snow_cm_min", "snow_cm_min"):
        val = (cfg.get("events") or {}).get(key)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            problems.append(f"events.{key} must be a number")
        elif val < 0:
            problems.append(f"events.{key} must not be negative")

    # Set by the Config page's Video quality slider; 0 = uncapped.
    bitrate = (cfg.get("daily_video") or {}).get("max_bitrate_mbps")
    if bitrate is not None:
        if isinstance(bitrate, bool) or not isinstance(bitrate, (int, float)):
            problems.append("daily_video.max_bitrate_mbps must be a number")
        elif bitrate < 0:
            problems.append("daily_video.max_bitrate_mbps must not be negative (0 = uncapped)")

    # RL-30: retries of a camera-day that has frames but no daily video.
    dv = cfg.get("daily_video") or {}
    for key, spec, valid in (("retry_attempts", DAILY_RETRY_ATTEMPTS, daily_retry_attempts_valid),
                             ("retry_per_night", DAILY_RETRY_PER_NIGHT, daily_retry_per_night_valid)):
        if dv.get(key) is not None and not valid(dv[key]):
            problems.append(f"daily_video.{key} must be a whole number between {spec[1]} and {spec[2]}")

    # RL-46: frames of another resolution than the day's usual one.
    if dv.get("max_mismatched_frames") is not None and not daily_max_mismatched_valid(
            dv["max_mismatched_frames"]):
        problems.append("daily_video.max_mismatched_frames must be a whole number of frames "
                        f"between {DAILY_MAX_MISMATCHED[1]} and {DAILY_MAX_MISMATCHED[2]} "
                        "(0 = always resize)")
    mode = (cfg.get("yearly") or {}).get("mismatched_resolution")
    if mode is not None and (not isinstance(mode, str) or mode not in YEARLY_MISMATCH_MODES):
        problems.append("yearly.mismatched_resolution must be one of: " + ", ".join(YEARLY_MISMATCH_MODES))
    check = (cfg.get("capture") or {}).get("resolution_check")
    if check is not None and not isinstance(check, bool):
        problems.append("capture.resolution_check must be true or false")

    # RL-45: hardware encoding.
    encoder = dv.get("encoder")
    if encoder is not None and (not isinstance(encoder, str) or encoder not in VIDEO_ENCODERS):
        problems.append("daily_video.encoder must be one of: " + ", ".join(VIDEO_ENCODERS))
    device = dv.get("vaapi_device")
    if device is not None and not vaapi_device_valid(device):
        problems.append("daily_video.vaapi_device must be a device node under /dev/dri/ "
                        "(for example /dev/dri/renderD128)")

    # events_video: only the new/changed keys — adding checks for pre-existing
    # fps/crf/preset would be scope creep, a behaviour change unrelated to
    # this feature.
    evcfg = cfg.get("events_video") or {}
    for key in ("min_seconds", "min_frames", "gap_minutes"):
        val = evcfg.get(key)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            problems.append(f"events_video.{key} must be a number")
        elif val < 0:
            problems.append(f"events_video.{key} must not be negative")

    gap_by_tag = evcfg.get("gap_minutes_by_tag")
    if gap_by_tag is not None:
        if not isinstance(gap_by_tag, dict):
            problems.append("events_video.gap_minutes_by_tag must be a mapping")
        else:
            for tag, val in gap_by_tag.items():
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    problems.append(f"events_video.gap_minutes_by_tag[{tag!r}] must be a number")
                elif val < 0:
                    problems.append(f"events_video.gap_minutes_by_tag[{tag!r}] must not be negative")

    # RL-57: optional ceiling on a weather-event clip. 0 = off; anything else
    # must leave room for the floor, or the cap would be silently raised.
    # The floor is min_seconds, or its default when neither it nor the legacy
    # min_frames is set; a legacy min_frames alone is in frames, so skip then.
    min_s = evcfg.get("min_seconds")
    if isinstance(min_s, (int, float)) and not isinstance(min_s, bool):
        floor = min_s
    elif min_s is None and evcfg.get("min_frames") is None:
        floor = DEFAULT_EVENT_MIN_SECONDS
    else:
        floor = None

    def check_max(label, val):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            problems.append(f"{label} must be a number")
        elif val < 0:
            problems.append(f"{label} must not be negative")
        elif val != 0 and floor is not None and val < floor:
            problems.append(f"{label} must be 0 (off) or at least min_seconds")

    if evcfg.get("max_seconds") is not None:
        check_max("events_video.max_seconds", evcfg["max_seconds"])
    max_by_tag = evcfg.get("max_seconds_by_tag")
    if max_by_tag is not None:
        if not isinstance(max_by_tag, dict):
            problems.append("events_video.max_seconds_by_tag must be a mapping")
        else:
            for tag, val in max_by_tag.items():
                check_max(f"events_video.max_seconds_by_tag[{tag!r}]", val)

    # The Forecast tab's window. Open-Meteo serves 10 days and no more, so a
    # larger number would silently be clamped rather than do what was asked.
    days = (cfg.get("events") or {}).get("forecast_days")
    if days is not None:
        if isinstance(days, bool) or not isinstance(days, int):
            problems.append("events.forecast_days must be a whole number")
        elif not 1 <= days <= MAX_FORECAST_DAYS:
            problems.append(f"events.forecast_days must be between 1 and {MAX_FORECAST_DAYS} "
                            "(the forecast APIs don't reach further out)")

    # A bad value would silently fall back to the default inside the build, so
    # say so here instead.
    stale = (cfg.get("storage") or {}).get("stale_build_cleanup_hours")
    if stale is not None and (isinstance(stale, bool) or not isinstance(stale, (int, float))
                              or stale < 0):
        problems.append("storage.stale_build_cleanup_hours must be a number of hours, "
                        "0 or more (0 turns the cleanup off)")
    wait = (cfg.get("storage") or {}).get("build_lock_wait_minutes")
    if wait is not None and not build_lock_wait_minutes_valid(wait):
        problems.append("storage.build_lock_wait_minutes must be a whole number of "
                        f"minutes between {BUILD_LOCK_WAIT_MINUTES[1]} and "
                        f"{BUILD_LOCK_WAIT_MINUTES[2]}")
    history_days = (cfg.get("storage") or {}).get("build_history_days")
    if history_days is not None and not build_history_days_valid(history_days):
        problems.append("storage.build_history_days must be a whole number of days between "
                        f"{BUILD_HISTORY_DAYS[1]} and {BUILD_HISTORY_DAYS[2]}")
    detail = (cfg.get("storage") or {}).get("sprite_detail")
    if detail is not None and (not isinstance(detail, str) or detail not in SPRITE_DETAILS):
        problems.append("storage.sprite_detail must be one of: " + ", ".join(SPRITE_DETAILS))
    problems += validate_mqtt(cfg.get("mqtt"))
    problems += control.validate_settings(cfg.get("control"))

    # Minimum poll interval — faster than this risks overloading the camera/NVR.
    for path, val in (("capture.interval_seconds", (cfg.get("capture") or {}).get("interval_seconds")),
                      ("events.burst_interval_seconds", (cfg.get("events") or {}).get("burst_interval_seconds"))):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        if val < MIN_INTERVAL_SECONDS:
            problems.append(f"{path} must be at least {MIN_INTERVAL_SECONDS} seconds "
                            "— faster polling can overload the camera/NVR")

    return problems


def validate_mqtt(m):
    """Problems with the optional `mqtt` section (Home Assistant publishing)."""
    if m is None:
        return []
    if not isinstance(m, dict):
        return ["mqtt must be a mapping"]
    problems = []
    for key in ("enabled", "tls", "commands_enabled"):
        if m.get(key) is not None and not isinstance(m.get(key), bool):
            problems.append(f"mqtt.{key} must be true or false")
    for key in ("host", "username", "tls_ca", "base_url", "client_id"):
        if m.get(key) is not None and not isinstance(m.get(key), str):
            problems.append(f"mqtt.{key} must be text")
    if m.get("enabled") and not str(m.get("host") or "").strip():
        problems.append("mqtt.host is required when MQTT is enabled")
    port = m.get("port")
    if port is not None and (isinstance(port, bool) or not isinstance(port, int)
                             or not 1 <= port <= 65535):
        problems.append("mqtt.port must be a whole number between 1 and 65535")
    pw = m.get("password")
    if pw and not (isinstance(pw, str) and ENV_VAR_RE.match(pw)):
        problems.append('mqtt.password must reference an environment variable like '
                        '"${MQTT_PASSWORD}" (never a literal secret) — set the real '
                        "value in .env")
    node = m.get("node_id")
    if node is not None and not (isinstance(node, str) and MQTT_SLUG_RE.match(node)):
        problems.append("mqtt.node_id may only contain a-z, 0-9, '_' and '-'")
    prefix = m.get("discovery_prefix")
    if prefix is not None and not (isinstance(prefix, str) and re.match(
            r"^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$", prefix.strip("/"))):
        problems.append("mqtt.discovery_prefix may only contain letters, digits, '_', '-' "
                        "and '/' between levels")
    base = m.get("base_url")
    if base and not (isinstance(base, str) and re.match(r"^https?://\S+$", base.strip())):
        problems.append("mqtt.base_url must start with http:// or https://")
    rate = m.get("command_rate_per_minute")
    if rate is not None and (isinstance(rate, bool) or not isinstance(rate, int)
                             or not 1 <= rate <= COMMAND_RATE_MAX):
        problems.append("mqtt.command_rate_per_minute must be a whole number between "
                        f"1 and {COMMAND_RATE_MAX}")
    interval = m.get("publish_interval_seconds")
    if interval is not None:
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            problems.append("mqtt.publish_interval_seconds must be a number")
        elif interval < MIN_INTERVAL_SECONDS:
            problems.append(f"mqtt.publish_interval_seconds must be at least "
                            f"{MIN_INTERVAL_SECONDS}")
    return problems
