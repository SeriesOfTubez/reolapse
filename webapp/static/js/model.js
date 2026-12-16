// Pure logic for the ReoLapse UI: no DOM, no fetch, no globals beyond the one it
// exports. Loaded as a classic script in the browser (window.ReoModel) and as a
// CommonJS module by `node --test` (webapp/static/js/tests/). Keep it that way:
// anything that needs the page belongs in app.js.
(function (root, factory) {
  const model = factory();
  if (typeof module === "object" && module.exports) module.exports = model;
  else root.ReoModel = model;
}(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  // ---- Config access ------------------------------------------------------
  // The Config page edits the object GET /api/config returned IN PLACE and
  // POSTs that same object back, so a key the form has no control for
  // (ptz_home, force_tags, deflicker_by_tag, gap_minutes_by_tag, ...) survives
  // a save untouched. Nothing here rebuilds a config from the form's fields.

  function cfgGet(cfg, path, dflt) {
    let obj = cfg;
    for (const p of path.split(".")) {
      if (obj == null) return dflt;
      obj = obj[p];
    }
    return obj === undefined || obj === null ? dflt : obj;
  }

  function cfgSet(cfg, path, value) {
    const parts = path.split(".");
    let obj = cfg;
    for (let i = 0; i < parts.length - 1; i++) {
      if (obj[parts[i]] == null || typeof obj[parts[i]] !== "object") obj[parts[i]] = {};
      obj = obj[parts[i]];
    }
    obj[parts[parts.length - 1]] = value;
  }

  // Removes a key entirely (vs. cfgSet(path, null), which would leave a dead
  // "key: null" line in the saved config.yaml).
  function cfgDelete(cfg, path) {
    const parts = path.split(".");
    let obj = cfg;
    for (let i = 0; i < parts.length - 1; i++) {
      if (obj[parts[i]] == null || typeof obj[parts[i]] !== "object") return;
      obj = obj[parts[i]];
    }
    delete obj[parts[parts.length - 1]];
  }

  // ---- Accent -------------------------------------------------------------
  // Must agree with ACCENT_COLORS / LEGACY_ACCENTS in webapp/app.py and the
  // [data-accent] blocks in css/app.css (tests/test_rl21_ui.py checks all three).
  const ACCENT_HEX = {
    rose: "#ee79a1", tangerine: "#f0954c", lime: "#aace59", teal: "#39c9bc",
    blue: "#5b9cf5", indigo: "#7c8cf8", violet: "#a78bfa", orchid: "#d68be8",
    graphite: "#c9ccd3",
  };
  const DEFAULT_ACCENT = "indigo";
  const LEGACY_ACCENTS = {
    purple: "violet", amber: "tangerine", red: "tangerine", yellow: "lime", green: "teal",
  };

  function resolveAccent(name) {
    if (typeof name === "string") {
      if (Object.prototype.hasOwnProperty.call(ACCENT_HEX, name)) return name;
      if (Object.prototype.hasOwnProperty.call(LEGACY_ACCENTS, name)) return LEGACY_ACCENTS[name];
    }
    return DEFAULT_ACCENT;
  }

  // ---- Wind / tag lists (RL-23) --------------------------------------------
  // Before `wind` existed, gusts tagged `storm`. A config that still has the
  // legacy events.storm_gust_kmh, has no events.wind_gust_kmh, and mentions
  // `wind` in neither tag list is pre-split: wherever `storm` is listed, `wind`
  // counts too. Must agree with events.effective_tags in events.py.
  const TAG_LISTS = {burst_tags: "events.burst_tags", video_tags: "events_video.tags"};

  function isPreSplit(cfg) {
    return cfgGet(cfg, "events.storm_gust_kmh", null) != null
      && cfgGet(cfg, "events.wind_gust_kmh", null) == null
      && !Object.values(TAG_LISTS).some(path => (cfgGet(cfg, path, []) || []).includes("wind"));
  }

  function effectiveTags(cfg, key) {
    const tags = [...(cfgGet(cfg, TAG_LISTS[key], []) || [])];
    if (isPreSplit(cfg) && tags.includes("storm") && !tags.includes("wind")) tags.push("wind");
    return tags;
  }

  // Gust threshold: wind_gust_kmh, else the legacy storm_gust_kmh, else 60.
  function windGustMin(cfg) {
    const legacy = Number(cfgGet(cfg, "events.storm_gust_kmh", 60));
    const v = Number(cfgGet(cfg, "events.wind_gust_kmh", legacy));
    return Number.isFinite(v) ? v : 60;
  }

  // ---- Render-time migrations ----------------------------------------------
  // Applied once, right after the config is fetched and BEFORE the dirty
  // snapshot is taken, so what the screen shows is what a Save would write and
  // merely opening the page is never "unsaved changes".
  function migrateConfig(cfg) {
    // A zone left unset means "auto": the form writes "" for it.
    if (cfgGet(cfg, "capture.timezone", null) == null) cfgSet(cfg, "capture.timezone", "");
    // events_video.min_frames was renamed min_seconds (still honoured by the
    // build, but invisible in the UI's units).
    if (cfgGet(cfg, "events_video.min_seconds", null) == null
        && cfgGet(cfg, "events_video.min_frames", null) != null) {
      const fps = cfgGet(cfg, "events_video.fps", 30) || 30;
      const minFrames = cfgGet(cfg, "events_video.min_frames", 30);
      cfgSet(cfg, "events_video.min_seconds", Math.round((minFrames / fps) * 10) / 10);
      cfgDelete(cfg, "events_video.min_frames");
    }
    // RL-23: gusts became their own `wind` event. Rename the threshold and,
    // for a pre-split config, write `wind` next to `storm` in both tag lists so
    // the saved config says what the implicit rule used to. Idempotent: after
    // one pass the legacy key is gone and the lists mention wind.
    if (cfgGet(cfg, "events.storm_gust_kmh", null) != null) {
      if (isPreSplit(cfg)) {
        Object.values(TAG_LISTS).forEach(path => {
          const list = cfgGet(cfg, path, null);
          if (!Array.isArray(list)) return;
          const at = list.indexOf("storm");
          if (at >= 0 && !list.includes("wind")) list.splice(at + 1, 0, "wind");
        });
      }
      if (cfgGet(cfg, "events.wind_gust_kmh", null) == null) {
        cfgSet(cfg, "events.wind_gust_kmh", cfgGet(cfg, "events.storm_gust_kmh", 60));
      }
      cfgDelete(cfg, "events.storm_gust_kmh");
    }
    // Old accent names are shown as, and saved back as, the new ones.
    const accent = cfgGet(cfg, "webapp.accent_color", null);
    if (typeof accent === "string" && !Object.prototype.hasOwnProperty.call(ACCENT_HEX, accent)) {
      cfgSet(cfg, "webapp.accent_color", resolveAccent(accent));
    }
    return cfg;
  }

  // ---- Unsaved-change tracking ---------------------------------------------
  function snapshotConfig(cfg) { return JSON.stringify(cfg); }

  // Leaf paths whose value differs between a snapshot (JSON string) and the
  // current config. Objects are walked; arrays and scalars compare by value.
  function changedPaths(snapshot, cfg) {
    const before = JSON.parse(snapshot);
    const out = [];
    (function walk(a, b, prefix) {
      const isObj = v => v !== null && typeof v === "object" && !Array.isArray(v);
      // A section that exists on only one side is walked too, so a newly added
      // mqtt: block reports mqtt.enabled, not just "mqtt".
      const objOrNone = v => isObj(v) || v === undefined;
      if ((isObj(a) || isObj(b)) && objOrNone(a) && objOrNone(b)) {
        const keys = new Set([...Object.keys(a || {}), ...Object.keys(b || {})]);
        keys.forEach(k => walk((a || {})[k], (b || {})[k], prefix ? prefix + "." + k : k));
      } else if (JSON.stringify(a) !== JSON.stringify(b)) {
        out.push(prefix);
      }
    }(before, JSON.parse(JSON.stringify(cfg)), ""));
    return out;
  }

  function isDirty(snapshot, cfg) {
    return snapshot != null && snapshotConfig(cfg) !== snapshot;
  }

  // ---- Config page: sections, routing, dependent fields --------------------
  // Config shows one section at a time (D5/D6). The URL hash records which, so
  // Back and links work: #config/capture, #config/video, ... Order is the menu's.
  const DOCS_BASE = "https://github.com/SeriesOfTubez/reolapse/wiki/";
  const CONFIG_SECTIONS = [
    {id: "capture", title: "Capture", docs: "Configuration-Reference"},
    {id: "weather", title: "Location & weather", docs: "Weather-and-Storm-Detection"},
    {id: "video", title: "Video", docs: "Storage-and-Performance"},
    {id: "yearly", title: "Yearly video", docs: "Storage-and-Performance"},
    {id: "events", title: "Event clips", docs: "Storage-and-Performance"},
    {id: "storage", title: "Storage & retention", docs: "Storage-and-Performance"},
    {id: "cameras", title: "Cameras", docs: "PTZ-and-Night-Capture"},
    {id: "homeassistant", title: "Home Assistant", docs: "Home-Assistant"},
    {id: "web", title: "Web UI & access", docs: "Security"},
  ];
  const DEFAULT_SECTION = CONFIG_SECTIONS[0].id;

  function isSectionId(id) {
    return typeof id === "string" && CONFIG_SECTIONS.some(s => s.id === id);
  }

  // null when the hash is not a Config hash at all; otherwise a valid section id.
  // "#config", "#config/" and "#config/<unknown>" all land on the first section.
  function sectionFromHash(hash) {
    const m = /^#config(?:\/([^/?#]*))?\/?$/.exec(typeof hash === "string" ? hash : "");
    if (!m) return null;
    return isSectionId(m[1]) ? m[1] : DEFAULT_SECTION;
  }

  function hashForSection(id) {
    return "#config/" + (isSectionId(id) ? id : DEFAULT_SECTION);
  }

  function docsUrl(id) {
    const s = CONFIG_SECTIONS.find(x => x.id === id);
    return s ? DOCS_BASE + s.docs : null;
  }

  // A field that only means something while another setting is on is HIDDEN
  // (not explained away) when it is off. Rules are named so app.js can tag a
  // row with one; `cam:<i>:window` / `cam:<i>:events` are the per-camera ones.
  // Hidden fields keep their values: a save writes exactly what is in the config.
  const VISIBILITY = {
    daylight: c => !!cfgGet(c, "capture.daylight_window.enabled", false),
    fixedWindow: c => !cfgGet(c, "capture.daylight_window.enabled", false),
    weather: c => !!cfgGet(c, "events.weather_enabled", false),
    mqtt: c => !!cfgGet(c, "mqtt.enabled", false),
    mqttTls: c => !!cfgGet(c, "mqtt.enabled", false) && !!cfgGet(c, "mqtt.tls", false),
  };
  const CAMERA_RULE = /^cam:(\d+):(window|events)$/;

  function knownRule(rule) {
    return Object.prototype.hasOwnProperty.call(VISIBILITY, rule) || CAMERA_RULE.test(rule);
  }

  function ruleVisible(cfg, rule) {
    if (Object.prototype.hasOwnProperty.call(VISIBILITY, rule)) return VISIBILITY[rule](cfg);
    const m = CAMERA_RULE.exec(rule);
    if (!m) return true;   // an unknown rule never hides anything (a test checks the names)
    const i = m[1];
    if (m[2] === "window") {
      // A camera follows the global daylight window until it pins its own.
      return !!cfgGet(cfg, `cameras.${i}.daylight_window.enabled`,
                      cfgGet(cfg, "capture.daylight_window.enabled", false));
    }
    return !!cfgGet(cfg, `cameras.${i}.events_enabled`, true);
  }

  // ---- Hints: a one-sentence summary and the rest -----------------------------
  // The summary is shown; the rest goes in a "More" fold. Nothing is dropped:
  // summary + " " + more is the original text. A full stop only ends a
  // sentence when whitespace and then a capital, digit, quote or bracket follow,
  // and not after an abbreviation ("e.g. 10s", "i.e. ..."), so a decimal like
  // 0.1 mm or a path never splits.
  // A first sentence longer than SUMMARY_MAX characters ends instead at its first
  // spaced em dash between SUMMARY_MIN and SUMMARY_MAX characters in; the dash
  // opens the fold.
  const SUMMARY_MIN = 40, SUMMARY_MAX = 140;
  const ABBREVIATION = /(?:^|[\s(])(?:e\.g|i\.e|vs|etc|approx)$/i;
  function splitHint(text) {
    const s = String(text == null ? "" : text).replace(/\s+/g, " ").trim();
    const boundary = /[.!?](?=\s+[A-Z0-9"“`(*])/g;
    let m;
    let cut = s.length;
    while ((m = boundary.exec(s)) !== null) {
      if (s[m.index] === "." && ABBREVIATION.test(s.slice(0, m.index))) continue;
      cut = m.index + 1;
      break;
    }
    if (cut > SUMMARY_MAX) {
      const dash = s.indexOf(" — ", SUMMARY_MIN);
      if (dash >= 0 && dash <= SUMMARY_MAX) cut = dash;
    }
    return {summary: s.slice(0, cut), more: s.slice(cut).trim()};
  }

  // ---- Unsaved-change count (footer) -----------------------------------------
  // Never 0 while the config differs from the snapshot at all (a key deleted and
  // put back with the same value changes the JSON text but no leaf path).
  function dirtyCount(snapshot, cfg) {
    if (!isDirty(snapshot, cfg)) return 0;
    return Math.max(1, changedPaths(snapshot, cfg).length);
  }

  function dirtyLabel(n) {
    return n > 0 ? `${n} unsaved ${n === 1 ? "change" : "changes"}` : "";
  }

  // DOM replaceChildren() stringifies null/undefined/false into a "null" text
  // node, so anything built with a conditional goes through here first.
  function compactChildren(list) {
    return (list || []).filter(Boolean);
  }

  // Whether Save is off (RL-54). `dirty` is the unsaved-change
  // count, `writeProblem` the server's config_write_problem text (or null).
  function saveDisabled(dirty, saving, writeProblem) {
    return !!writeProblem || !dirty || !!saving;
  }

  // ---- Slider presets ------------------------------------------------------
  // The slider's position is derived by matching the config's raw numbers
  // against a preset table; nothing about the choice itself is stored.
  const STORM_SENSITIVITY_PRESETS = [
    {name: "Conservative",
     blurb: "Only severe storms. Few false alarms, but pop-up storms will be missed.",
     values: {"events.storm_cape_min": 1500, "events.storm_precip_mm": 0.5}},
    {name: "Balanced",
     blurb: "Catches most real storms without tagging ordinary rain.",
     values: {"events.storm_cape_min": 800, "events.storm_precip_mm": 0.1}},
    {name: "Aggressive",
     blurb: "Catches weak and pop-up storms; expect some heavy showers tagged as storms.",
     values: {"events.storm_cape_min": 400, "events.storm_precip_mm": 0.1}},
  ];
  // Gust values are the ones the storm presets used to carry, so an existing
  // config lands on the same named tier for both sliders after migration.
  const WIND_SENSITIVITY_PRESETS = [
    {name: "Conservative",
     blurb: "Only strong gust fronts and squalls.",
     values: {"events.wind_gust_kmh": 80}},
    {name: "Balanced",
     blurb: "Gusty days that move clouds and trees noticeably.",
     values: {"events.wind_gust_kmh": 60}},
    {name: "Aggressive",
     blurb: "Breezy days too; expect more clips.",
     values: {"events.wind_gust_kmh": 45}},
  ];
  const SNOW_SENSITIVITY_PRESETS = [
    {name: "Conservative",
     blurb: "Only real accumulation. Flurries are ignored.",
     values: {"events.snow_cm_min": 0.5}},
    {name: "Balanced",
     blurb: "Any measurable snowfall in the reporting interval.",
     values: {"events.snow_cm_min": 0.1}},
    {name: "Aggressive",
     blurb: "Any snow at all, including a reported trace with no accumulation.",
     values: {"events.snow_cm_min": 0.0}},
  ];
  // Lowest -> highest. Applies to daily, yearly and event videos alike. "High"
  // is the shipped default; a config with neither key set renders as Custom,
  // since the build then keeps full resolution with a 30 Mbps cap.
  const VIDEO_QUALITY_PRESETS = [
    {name: "Compact",
     blurb: "Smallest files and the easiest to stream, e.g. over Wi-Fi or a remote connection. Fine detail is softer.",
     values: {"daily_video.max_height": 720, "daily_video.max_bitrate_mbps": 8}},
    {name: "Balanced",
     blurb: "Full HD. Plays smoothly almost anywhere at a fraction of the disk space.",
     values: {"daily_video.max_height": 1080, "daily_video.max_bitrate_mbps": 20}},
    {name: "High",
     blurb: "Sharp enough for a large screen while still streaming smoothly on a home network.",
     values: {"daily_video.max_height": 1440, "daily_video.max_bitrate_mbps": 30}},
    {name: "Original",
     blurb: "Full camera resolution, no bitrate cap. Largest files, and high-resolution cameras can stutter or stall when played in the browser.",
     values: {"daily_video.max_height": 0, "daily_video.max_bitrate_mbps": 0}},
  ];

  // The values a preset group currently has in `cfg`. A key that isn't in the
  // config reads as opts.defaults[path] if given, else the default tier's value.
  function presetCurrentValues(cfg, presets, defaultIndex, defaults) {
    const values = {};
    Object.keys(presets[0].values).forEach(path => {
      const dflt = defaults && path in defaults ? defaults[path] : presets[defaultIndex].values[path];
      values[path] = cfgGet(cfg, path, dflt);
    });
    return values;
  }

  // Index of the preset whose numbers all match exactly, or -1 (= "Custom").
  // Never the nearest tier: the numbers in the file are what runs.
  function matchPresetIndex(presets, values) {
    const paths = Object.keys(presets[0].values);
    return presets.findIndex(preset =>
      paths.every(path => Math.abs(Number(values[path]) - preset.values[path]) < 1e-9));
  }

  // ---- Forecast: would this event record? (RL-23 "Records" chip) -----------
  const RECORDABLE = ["storm", "wind", "snow"];

  function presetNameFor(presets, defaultIndex, cfg) {
    const idx = matchPresetIndex(presets, presetCurrentValues(cfg, presets, defaultIndex));
    return idx >= 0 ? presets[idx].name : "custom";
  }

  // The decision, pure. `cfg` is a config (or the slice /api/forecast returns
  // as `recording`), `event` a forecast event, `cameras` the camera objects
  // ({name, events_enabled}). Returns {records, actions, cameras, reason}:
  // actions is a subset of ["burst", "clip"]; reason is the sentence the chip
  // shows ("would", never "will") or, when records is false, why not.
  function wouldRecord(cfg, event, cameras) {
    const no = reason => ({records: false, actions: [], cameras: [], reason});
    const kind = event && event.kind;
    if (!RECORDABLE.includes(kind)) return no("This kind of event does not trigger recording.");
    if (!cfgGet(cfg, "events.weather_enabled", false)) return no("Weather tagging is off.");

    const actions = [];
    if (effectiveTags(cfg, "burst_tags").includes(kind)) actions.push("burst");
    if (effectiveTags(cfg, "video_tags").includes(kind)) actions.push("clip");
    if (!actions.length) return no(`${kind} is not in your burst tags or event clip tags.`);

    // Cameras that opted out of events neither burst nor get a clip.
    const names = (cameras || []).filter(c => c && c.events_enabled !== false).map(c => c.name);
    if (!names.length) return no("No camera follows weather events.");

    let what;
    if (kind === "wind") {
      const min = windGustMin(cfg);
      // The effective threshold (legacy key included), not the raw new key.
      const at = matchPresetIndex(WIND_SENSITIVITY_PRESETS, {"events.wind_gust_kmh": min});
      const tier = at >= 0 ? WIND_SENSITIVITY_PRESETS[at].name : "custom";
      // An NWS-only wind event has no Open-Meteo gust to quote; an NWS wind
      // alert tags wind live whatever the gust setting.
      what = event.peak_gust == null
        ? "the National Weather Service expects high wind"
        : `gusts up to ${event.peak_gust} km/h, at or above your ${min} km/h (${tier})`;
    } else if (kind === "storm") {
      what = "thunderstorm conditions, judged by your storm sensitivity ("
        + presetNameFor(STORM_SENSITIVITY_PRESETS, 1, cfg) + ")";
    } else {
      const min = Number(cfgGet(cfg, "events.snow_cm_min", 0));
      const hourly = Array.isArray(event.hourly_snow_cm) ? event.hourly_snow_cm : [];
      const peak = hourly.length ? Math.max(...hourly.map(Number)) : 0;
      // The live check needs measurable snowfall that clears snow_cm_min.
      if (!(peak > 0 && peak >= min)) return no(`No forecast hour reaches your ${min} cm snow setting.`);
      const tier = presetNameFor(SNOW_SENSITIVITY_PRESETS, 1, cfg);
      what = `up to ${peak} cm of snow in an hour, at or above your ${min} cm (${tier}). `
        + "This is approximate: the live check runs every poll";
    }
    const interval = cfgGet(cfg, "events.burst_interval_seconds", 10);
    const parts = [];
    if (actions.includes("burst")) parts.push(`Capture speeds up to every ${interval} s`);
    if (actions.includes("clip")) parts.push(`a ${kind} clip is built`);
    const doing = parts.length === 2 ? `${parts[0]} and ${parts[1]}.`
      : parts[0].charAt(0).toUpperCase() + parts[0].slice(1) + ".";
    return {
      records: true, actions, cameras: names,
      reason: `If the forecast holds, this would trigger a ${kind} recording: ${what}. `
        + `${doing} Cameras: ${names.join(", ")}.`,
    };
  }

  // Icon name for an event tag (labels in the Events list, Forecast chips).
  const MOON_TAGS = ["full-moon", "blue-moon", "harvest-moon", "blood-moon", "lunar-eclipse"];
  function tagIconName(tag) {
    if (tag === "wind") return "wind-cloud";
    if (tag === "storm") return "cloud-bolt";
    if (tag === "snow") return "snowflake";
    if (MOON_TAGS.includes(tag)) return "moon";
    return null;
  }

  // ---- When a setting applies (RL-21 Phase 3, P3-4) ---------------------------
  // Every field the Config page renders, tagged by WHEN the behaviour it
  // controls changes:
  //   now      applied live: by capture (it reloads config.yaml within ~5 s, RL-26)
  //            and/or by the web app. `by` says which.
  //   build    only build_timelapse.py acts on it, so it applies at the next build.
  //            `consumer` is the file:line that reads it.
  //   restart  bound when a process starts: `service` is the one to restart. These
  //            are the keys in RESTART_ONLY (webapp/app.py).
  // Display-only readers (storage_stats estimates, the Forecast "Records" chip)
  // do not count. `cameras.*` stands for any camera index.
  const APPLIES = {};
  function tag(when, paths, extra) {
    paths.forEach(path => { APPLIES[path] = Object.assign({when}, extra); });
  }
  tag("now", [
    "capture.timezone", "capture.interval_seconds", "capture.start_time", "capture.end_time",
    "capture.daylight_window.enabled", "capture.daylight_window.mode",
    "capture.daylight_window.buffer_minutes",
    "cameras.*", "cameras.*.name", "cameras.*.host", "cameras.*.channel", "cameras.*.username",
    "cameras.*.password", "cameras.*.https", "cameras.*.verify_ssl", "cameras.*.interval_seconds",
    "cameras.*.events_enabled", "cameras.*.daylight_window.enabled",
    "cameras.*.daylight_window.mode", "cameras.*.daylight_window.buffer_minutes",
    "events.zip", "events.latitude", "events.longitude", "events.weather_enabled",
    "events.lunar_enabled", "events.season_enabled", "events.poll_minutes",
    "events.burst_interval_seconds", "events.burst_tags", "events.storm_cape_min",
    "events.storm_precip_mm", "events.wind_gust_kmh", "events.snow_cm_min",
    "events.stale_grace_minutes",
    "storage.keep_snapshots_days",   // pruned by capture (capture.py:350)
    "mqtt.enabled", "mqtt.host", "mqtt.port", "mqtt.username", "mqtt.password", "mqtt.tls",
    "mqtt.tls_ca", "mqtt.node_id", "mqtt.discovery_prefix", "mqtt.base_url",
    "mqtt.publish_interval_seconds", "mqtt.commands_enabled", "mqtt.command_rate_per_minute",
  ], {by: ["capture"]});
  // Manual events and pause (RL-42): the web app clamps requests, capture and the
  // MQTT handler read the same limits.
  tag("now", ["control.manual_event_default_minutes", "control.manual_event_max_minutes",
              "control.manual_event_max_active", "control.pause_max_hours",
              "control.manual_event_overrides_opt_out"],
      {by: ["capture", "web"]});
  // The snapshot resolution check (RL-46) runs in capture and is re-read on every reload.
  tag("now", ["capture.resolution_check"], {by: ["capture"]});
  // The Forecast tab (web) and the MQTT "next forecast" sensor (capture) both read these.
  tag("now", ["events.forecast_days", "events.forecast_snow_cm_min"], {by: ["capture", "web"]});
  tag("now", ["webapp.accent_color", "webapp.autoplay", "webapp.session_hours", "webapp.login_max_failures",
              "webapp.login_window_seconds", "webapp.attention_offline_intervals",
              "webapp.attention_gap_minutes", "webapp.attention_disk_pct",
              "webapp.attention_disk_warn_pct", "webapp.attention_disk_full_mb",
              "webapp.attention_heavy_day_pct", "webapp.whats_new_days"], {by: ["web"]});
  const BUILD_CONSUMERS = {
    "daily_video.fps": "build_timelapse.py:1600", "daily_video.crf": "build_timelapse.py:1600",
    "daily_video.deflicker_size": "build_timelapse.py:1601",
    "daily_video.max_height": "build_timelapse.py:1602",
    "daily_video.max_bitrate_mbps": "build_timelapse.py:1240",
    "daily_video.preset": "build_timelapse.py:1604",
    "daily_video.include_events": "common.py:487",
    "control.manual_event_clip": "build_timelapse.py:1993",
    "daily_video.retention_days": "build_timelapse.py:1638",
    "cameras.*.include_events_in_daily": "common.py:485",
    "yearly.fps": "build_timelapse.py:2179", "yearly.crf": "build_timelapse.py:2179",
    "yearly.deflicker_size": "build_timelapse.py:2180", "yearly.preset": "build_timelapse.py:2183",
    "yearly.min_days_before_render": "build_timelapse.py:2157",
    "yearly.archive_frames_per_day": "build_timelapse.py:1371",
    "yearly.video_frames_per_day": "build_timelapse.py:1409",
    "yearly.video_window": "build_timelapse.py:1408",
    "yearly.retention_years": "build_timelapse.py:1663",
    "events_video.tags": "build_timelapse.py:1993",
    "events_video.min_seconds": "common.py:511",
    "events_video.max_seconds": "common.py:540",
    "events_video.gap_minutes": "common.py:572",
    "events_video.fps": "build_timelapse.py:2062", "events_video.crf": "build_timelapse.py:2062",
    "events_video.deflicker_size": "build_timelapse.py:2016",
    "events_video.preset": "build_timelapse.py:2069",
    "events_video.retention_days": "build_timelapse.py:1686",
    "storage.stale_build_cleanup_hours": "build_timelapse.py:288",
    "storage.build_lock_wait_minutes": "build_timelapse.py:2277",
    "storage.sprite_detail": "build_timelapse.py:1608",
    "storage.build_history_days": "common.py:1556",
    "daily_video.retry_attempts": "build_timelapse.py:651",
    "daily_video.retry_per_night": "build_timelapse.py:697",
    "daily_video.max_mismatched_frames": "build_timelapse.py:1314",
    "yearly.mismatched_resolution": "build_timelapse.py:2145",
    "daily_video.encoder": "build_timelapse.py:1026",
    "daily_video.vaapi_device": "build_timelapse.py:1029",
  };
  Object.keys(BUILD_CONSUMERS).forEach(path => {
    APPLIES[path] = {when: "build", consumer: BUILD_CONSUMERS[path]};
  });
  tag("restart", ["storage.root"], {service: "capture"});
  tag("restart", ["webapp.host", "webapp.port", "webapp.workers", "webapp.threads"], {service: "web"});

  // "cameras.2.host" -> "cameras.*.host".
  function normalizePath(path) {
    return String(path).replace(/^cameras\.\d+(?=\.|$)/, "cameras.*");
  }

  // The map entry for a config path, or null when it is not mapped.
  function appliesFor(path) {
    const entry = APPLIES[normalizePath(path)];
    return entry || null;
  }

  // The quiet tag a field carries: only "next build" and "restart" get one.
  function appliesTag(path) {
    const e = appliesFor(path);
    if (!e) return null;
    if (e.when === "build") {
      return {kind: "build", text: "Next build",
              title: "Applies the next time a video is built; rebuild a video to apply it to one that exists."};
    }
    if (e.when === "restart") {
      return {kind: "restart", text: e.service === "web" ? "Web restart" : "Capture restart",
              title: `Takes effect after the ${e.service} service restarts.`};
    }
    return null;
  }

  // Section-level tag: when most of a section's settings apply at the next
  // build (Video, in practice), one "Next build" tag on the section heading
  // replaces the same tag on every field, and only the fields that differ keep
  // one of their own: "Applies now" for a live setting, the restart tag as
  // before. Elsewhere the per-field tags are unchanged. `paths` are the
  // section's field paths; returns {heading: tag|null, fieldTag(path): tag|null}.
  const NOW_TAG = {kind: "now", text: "Applies now", title: "Takes effect as soon as you save."};
  const SECTION_TAG_MIN_FIELDS = 3;
  function sectionTagPlan(paths) {
    const list = paths || [];
    const build = list.filter(p => { const t = appliesTag(p); return t && t.kind === "build"; }).length;
    const hoist = list.length >= SECTION_TAG_MIN_FIELDS && build * 2 > list.length;
    const heading = hoist ? appliesTag(list.find(p => { const t = appliesTag(p); return t && t.kind === "build"; })) : null;
    return {
      heading,
      fieldTag(path) {
        const own = appliesTag(path);
        if (!heading) return own;
        if (own && own.kind === "build") return null;           // said once, on the heading
        if (own) return own;                                    // a restart
        const e = appliesFor(path);
        return e && e.when === "now" ? NOW_TAG : null;          // live: say so, or it reads as build
      },
    };
  }

  // Leaf paths that differ between a snapshot (JSON string) and a config, like
  // changedPaths, but cameras are walked per index (as cameras.<i>.<key>) so the
  // applies-map can tell a renamed camera from a changed capture interval. A
  // camera added or removed reports cameras.<i>.
  function changedFields(snapshot, cfg) {
    const before = JSON.parse(snapshot);
    const after = JSON.parse(JSON.stringify(cfg));
    const isObj = v => v !== null && typeof v === "object" && !Array.isArray(v);
    const out = [];
    (function walk(a, b, prefix) {
      if (prefix === "cameras" && (Array.isArray(a) || Array.isArray(b))) {
        const n = Math.max((a || []).length, (b || []).length);
        for (let i = 0; i < n; i++) {
          const x = (a || [])[i], y = (b || [])[i];
          if (x === undefined || y === undefined) out.push("cameras." + i);
          else walk(x, y, "cameras." + i);
        }
        return;
      }
      if ((isObj(a) || a === undefined) && (isObj(b) || b === undefined) && (isObj(a) || isObj(b))) {
        const keys = new Set([...Object.keys(a || {}), ...Object.keys(b || {})]);
        keys.forEach(k => walk((a || {})[k], (b || {})[k], prefix ? prefix + "." + k : k));
      } else if (JSON.stringify(a) !== JSON.stringify(b)) {
        out.push(prefix);
      }
    }(before, after, ""));
    return out;
  }

  // What a save changed, through the applies-map: {capture, web, build, restart}.
  // capture/web: a live setting that service reads changed; build: a build-only
  // setting changed; restart: services (not keys) that need one. A path the map
  // does not know counts as a live capture setting, the safe reading: the page
  // then waits for capture to confirm it. (A node test fails on any rendered
  // field missing from the map, so this fallback should never fire.)
  function classifyChanges(snapshot, cfg) {
    const out = {capture: false, web: false, build: false, restart: []};
    changedFields(snapshot, cfg).forEach(path => {
      const e = appliesFor(path) || {when: "now", by: ["capture"]};
      if (e.when === "build") out.build = true;
      else if (e.when === "restart") { if (!out.restart.includes(e.service)) out.restart.push(e.service); }
      else (e.by || ["capture"]).forEach(who => { out[who] = true; });
    });
    return out;
  }

  // Services needing a restart, from the server's restart_needed names
  // ("webapp.port", "storage.root", ...), in a fixed order.
  function restartServices(names) {
    const out = [];
    (names || []).forEach(name => {
      const e = APPLIES[name];
      if (e && e.when === "restart" && !out.includes(e.service)) out.push(e.service);
    });
    return ["web", "capture"].filter(s => out.includes(s));
  }

  // " · needs a web restart" / "... a capture restart" / "... a restart of both services".
  function restartCue(names) {
    const s = restartServices(names);
    if (!s.length) return "";
    if (s.length === 2) return " · needs a restart of both services";
    return ` · needs a ${s[0]} restart`;
  }

  // ---- Save confirmation (RL-26) -------------------------------------------
  // After a save the page polls /api/capture-config until capture reports
  // the same file signature it just wrote. Pure, so node tests cover it.
  const CAPTURE_CONFIRM_TIMEOUT_MS = 20000;

  function captureConfirm(savedKey, status, elapsedMs) {
    if (savedKey && status && status.signature_key === savedKey) {
      const at = typeof status.loaded_at === "string" ? status.loaded_at.slice(11, 19) : "";
      return {done: true, ok: true, at};
    }
    if (elapsedMs >= CAPTURE_CONFIRM_TIMEOUT_MS) return {done: true, ok: false};
    return {done: false};
  }

  // The footer line for a save (P3-2/P3-3): what it says depends on what changed.
  //   capture-affecting   "Saved · capture applied it at HH:MM:SS" (after the confirm poll)
  //   build-only          "Saved · applies at the next build"
  //   both                "... · video settings apply at the next build" after the capture part
  //   web-only / nothing  "Saved."
  // A restart is named by service, and only when the server says one is needed.
  // `changes` is classifyChanges() output; without it the save is treated as
  // capture-affecting (the pre-Phase-3 behaviour).
  function savedMessage(restartNeeded, confirm, changes) {
    const c = changes || {capture: true, build: false};
    const cue = restartCue(restartNeeded);
    const buildTail = "video settings apply at the next build";
    if (c.capture && confirm && confirm.done && !confirm.ok) {
      return {cls: "error", text: `Saved, but capture hasn't picked it up after `
        + `${CAPTURE_CONFIRM_TIMEOUT_MS / 1000} s. Is reolapse-capture running?`
        + (c.build ? ` · ${buildTail}` : "") + cue};
    }
    const parts = [];
    if (c.capture && confirm && confirm.done && confirm.ok) {
      parts.push(`capture applied it at ${confirm.at}`);
      if (c.build) parts.push(buildTail);
    } else if (c.build && !c.capture) {
      parts.push("applies at the next build");
    } else if (c.build) {
      parts.push(buildTail);
    }
    const text = parts.length ? "Saved · " + parts.join(" · ") : "Saved";
    return {cls: "ok", text: (cue || parts.length) ? text + cue : "Saved."};
  }

  // Whether the page should poll capture after this save.
  function needsCaptureConfirm(changes) { return !!(changes && changes.capture); }

  // ---- Toasts (P3-1) -------------------------------------------------------
  // Errors stay until closed; everything else leaves after 5 s.
  const TOAST_MS = 5000;
  function toastPlan(kind) {
    const isError = kind === "error";
    return {autoDismissMs: isError ? null : TOAST_MS, role: isError ? "alert" : "status"};
  }

  // ---- Header navigation (D9, P3-6) -----------------------------------------
  const NAV_ITEMS = [
    {type: "home", label: "Home"},
    {type: "videos", label: "Videos"},
    {type: "forecast", label: "Forecast"},
    {type: "storage", label: "Storage"},
    {type: "cameras", label: "Capture health"},
    {type: "config", label: "Config"},
  ];
  const VIDEO_VIEWS = ["videos"];
  function isVideoView(type) { return VIDEO_VIEWS.includes(type); }

  // RL-31: does a video start playing by itself? Only a deliberate choice (a
  // list click, Home's Play, a Home card link) always does; merely opening a
  // video view does so only when the autoplay setting is on. The setting must be
  // exactly true: anything else counts as off.
  function shouldAutoplay(opts) {
    const o = opts || {};
    return o.explicit === true || o.setting === true;
  }


  // ---- Home dashboard (RL-24) ---------------------------------------------
  // The thresholds are settings (RL-28): webapp.attention_* in config.yaml, served
  // in the `attention` object of /api/availability. ATTENTION holds the defaults
  // (the same as common.WEBAPP_SETTINGS); ATTENTION_LIMITS the [min, max] each
  // accepts. diskWarnPct is where the storage tile turns to a warning.
  // diskFullMb is the free space (MB) at or below which the disk counts as full;
  // heavyDayPct the % of the heaviest recent day's growth the free space must
  // cover (0 turns the heavy-day warning off) (RL-56).
  const ATTENTION = {offlineIntervals: 3, gapMinutes: 30, diskPct: 90, diskWarnPct: 80,
                     diskFullMb: 500, heavyDayPct: 100};
  const ATTENTION_LIMITS = {offlineIntervals: [1, 100], gapMinutes: [5, 1440],
                            diskPct: [51, 99], diskWarnPct: [50, 98],
                            diskFullMb: [50, 50000], heavyDayPct: [0, 500]};
  // The payload's key for each (snake_case, as the server writes them).
  const ATTENTION_KEYS = {offlineIntervals: "offline_intervals", gapMinutes: "gap_minutes",
                          diskPct: "disk_pct", diskWarnPct: "disk_warn_pct",
                          diskFullMb: "disk_full_mb", heavyDayPct: "heavy_day_pct"};

  // The thresholds to use, from the payload's `attention` object. The page never
  // trusts the payload blindly: a value that is missing, not a finite number or
  // out of range falls back to its default, per key. A warning level at or above
  // the disk-full level is an inverted pair, so both fall back together.
  function attentionSettings(raw) {
    const src = raw !== null && typeof raw === "object" ? raw : {};
    const out = {};
    Object.keys(ATTENTION).forEach(k => {
      const v = src[ATTENTION_KEYS[k]], [lo, hi] = ATTENTION_LIMITS[k];
      out[k] = typeof v === "number" && Number.isFinite(v) && v >= lo && v <= hi ? v : ATTENTION[k];
    });
    if (out.diskWarnPct >= out.diskPct) {
      out.diskPct = ATTENTION.diskPct;
      out.diskWarnPct = ATTENTION.diskWarnPct;
    }
    return out;
  }
  // A camera's badge shows "Gap today" once its longest gap passes this: at
  // least 5 minutes, and at least three of its own intervals.
  const GAP_BADGE_SECONDS = 300;
  const HOME_POLL_MS = 60000;

  // One camera's state from /api/availability: `latest` is its entry in the
  // payload's `latest` map (frame, age_seconds, in_window, interval_seconds)
  // and `today` its row in days[0] (longest_gap_seconds).
  //   offline  no frame for more than N intervals (attention.offline_intervals, 3 by
  //            default) while it should be capturing
  //   idle     outside its capture window (a daylight camera at night is not offline)
  //   cant_save  the same silence, but capture says it could not write the frame
  //            (latest.save_error, from capture's status file) or the disk is full
  //            (`disk.full`, see diskFull): the camera is fine, the disk is not (RL-56)
  //   none     no frame on disk at all
  //   gap      capturing, but today had a gap worth a badge
  //   online   otherwise
  // `disk` is optional ({full: boolean}); omitted it behaves as before.
  function cameraState(latest, today, attention, disk) {
    const l = latest || {};
    const t = attentionSettings(attention);
    if (l.age_seconds == null) return l.in_window === false ? "idle" : "none";
    const interval = Number(l.interval_seconds) > 0 ? Number(l.interval_seconds) : 60;
    if (l.in_window !== false && l.age_seconds > t.offlineIntervals * interval) {
      // Capture's own word wins: a local write failure (it carries a `problem`)
      // is a save error, while a camera capture saw time out or refuse is offline
      // whatever the disk is doing. Only without a status entry does a full
      // disk stand in for it.
      if (l.save_error) return l.save_error.problem ? "cant_save" : "offline";
      return disk && disk.full ? "cant_save" : "offline";
    }
    if (l.in_window === false) return "idle";
    const longest = Number((today || {}).longest_gap_seconds) || 0;
    if (longest >= Math.max(GAP_BADGE_SECONDS, 3 * interval)) return "gap";
    return "online";
  }

  const CAMERA_STATE_LABELS = {online: "Online", idle: "Idle", gap: "Gap today",
                               offline: "Offline", cant_save: "Can't save", none: "No frames"};
  // The badge colour for each state: neutral, success, warning or danger only.
  const CAMERA_STATE_TONES = {online: "success", idle: "neutral", gap: "warning",
                              offline: "danger", cant_save: "danger", none: "neutral"};

  // True when the disk is full: free space at or below attention.disk_full_mb,
  // or 100% used. `system` is /api/storage's `system` (live free space).
  function diskFull(system, attention) {
    const sys = system || {};
    const free = Number(sys.disk_free_gb), used = Number(sys.disk_used_pct);
    if (sys.disk_free_gb == null && sys.disk_used_pct == null) return false;
    const mb = attentionSettings(attention).diskFullMb;
    return (Number.isFinite(free) && free * 1024 <= mb) || (Number.isFinite(used) && used >= 100);
  }

  const SAVE_PROBLEM_TEXT = {read_only: "read-only file system", permission: "permission denied",
                             write_failed: "a write error"};

  // "A heavy day here adds about 32 GB (Dec 13) and only 22 GB is free." when the
  // free space is under attention.heavy_day_pct of the heaviest recent day's
  // growth (system.heavy_day, from the storage stats); null otherwise, or when
  // the check is off (0) or the data is missing.
  function heavyDayWarning(system, attention) {
    const sys = system || {};
    const pct = attentionSettings(attention).heavyDayPct;
    const hd = sys.heavy_day;
    if (!pct || !hd) return null;
    const gb = Number(hd.gb), free = Number(sys.disk_free_gb);
    if (!(Number.isFinite(gb) && gb > 0 && Number.isFinite(free))) return null;
    if (free >= gb * pct / 100) return null;
    const fmt = n => n >= 10 ? String(Math.round(n)) : String(Math.round(n * 10) / 10);
    const m = /^\d{4}-(\d{2})-(\d{2})$/.exec(String(hd.date || ""));
    const when = m && MONTH_NAMES[Number(m[1]) - 1] ? ` (${MONTH_NAMES[Number(m[1]) - 1]} ${Number(m[2])})` : "";
    return {gb, free, text: `A heavy day here adds about ${fmt(gb)} GB${when} and only ${fmt(free)} GB is free.`};
  }

  // Day-bar level for the 14-day strip: the same cut-offs as Capture health.
  function dayLevel(pct) {
    if (pct == null) return "none";
    return pct < 80 ? "bad" : pct < 98 ? "warn" : "ok";
  }

  // "3 s ago" / "5 min ago" / "2 h ago" / "3 d ago"
  function ageLabel(seconds) {
    if (seconds == null || !Number.isFinite(seconds)) return "";
    const s = Math.max(0, Math.round(seconds));
    if (s < 90) return `${s} s ago`;
    if (s < 5400) return `${Math.round(s / 60)} min ago`;
    if (s < 129600) return `${Math.round(s / 3600)} h ago`;
    return `${Math.round(s / 86400)} d ago`;
  }

  // "12 s" / "4 min" / "1.5 h"
  function lengthLabel(seconds) {
    if (seconds == null || !Number.isFinite(seconds)) return "\u2014";
    if (seconds < 90) return `${Math.round(seconds)} s`;
    if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
    return `${(seconds / 3600).toFixed(1)} h`;
  }

  // "2026-12-06 00:12:01" (the history's local time) or an ISO string with an
  // offset (a video's built_at) -> epoch ms. NaN when it is neither.
  function parseWhen(text) {
    if (typeof text !== "string") return NaN;
    return Date.parse(/^\d{4}-\d{2}-\d{2} \d/.test(text) ? text.replace(" ", "T") : text);
  }

  // "Today 00:12" / "Yesterday 00:10" / "Dec 3 00:10", in the browser's local time.
  function builtLabel(epochMs, nowMs) {
    if (!Number.isFinite(epochMs)) return "\u2014";
    const d = new Date(epochMs), now = new Date(nowMs);
    const day = x => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
    const diff = Math.round((day(now) - day(d)) / 86400000);
    const clock = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
    if (diff === 0) return `Today ${clock}`;
    if (diff === 1) return `Yesterday ${clock}`;
    return `${MONTH_NAMES[d.getMonth()]} ${d.getDate()} ${clock}`;
  }

  // Everything on Home that needs a person to look, worst first. `input`:
  //   cameras [{name, latest, today}]   buildStatus (/api/build-status)
  //   storage (/api/storage)            attention (the thresholds, see attentionSettings)
  // Each item: {key, severity "danger"|"warning", text, action} where action is
  // the page that explains it: "cameras", "storage" or "build-failure".
  function attentionItems(input) {
    const items = [];
    const t = attentionSettings((input || {}).attention);
    const cams = (input && input.cameras) || [];
    const sys = (((input || {}).storage || {}).system || {});
    const full = diskFull(sys, (input || {}).attention);
    const stateOf = c => cameraState(c.latest, c.today, (input || {}).attention, {full});
    // Cameras that cannot save because of the DISK collapse into one item: the
    // cameras are fine, and N "has sent no frame" lines point at the wrong place.
    let diskCams = 0;
    cams.forEach(c => {
      const state = stateOf(c);
      if (state === "offline") {
        const l = c.latest || {};
        items.push({key: `offline:${c.name}`, rank: 0, severity: "danger", action: "cameras",
                    text: `${c.name} has sent no frame for ${ageLabel(l.age_seconds).replace(" ago", "")}`});
      } else if (state === "cant_save") {
        const problem = ((c.latest || {}).save_error || {}).problem;
        if (!problem || problem === "disk_full") { diskCams += 1; return; }
        items.push({key: `cant_save:${c.name}`, rank: 0, severity: "danger", action: "cameras",
                    text: `${c.name} can't save frames: ${SAVE_PROBLEM_TEXT[problem] || SAVE_PROBLEM_TEXT.write_failed}`});
      }
    });
    if (diskCams) {
      items.push({key: "disk", rank: 0, severity: "danger", action: "storage",
                  text: `The disk is full: frames can't be saved (${diskCams} ${diskCams === 1 ? "camera" : "cameras"})`});
    }
    const used = Number(sys.disk_used_pct);
    if (!diskCams && Number.isFinite(used) && used >= t.diskPct) {
      items.push({key: "disk", rank: 1, severity: "danger", action: "storage",
                  text: `The disk is ${used}% full`});
    }
    const heavy = heavyDayWarning(sys, (input || {}).attention);
    if (heavy) {
      items.push({key: "heavy-day", rank: 1, severity: "warning", action: "storage", text: heavy.text});
    }
    const last = (((input || {}).buildStatus) || {}).last;
    const running = (((input || {}).buildStatus) || {}).state === "running";
    if (last && last.ok === false && !running) {
      const kind = last.kind ? `${last.kind} ` : "";
      items.push({key: "build", rank: 2, severity: "warning", action: "build-failure",
                  text: `The last ${kind}build${last.label ? " (" + last.label + ")" : ""} failed`});
    }
    cams.forEach(c => {
      const longest = Number((c.today || {}).longest_gap_seconds) || 0;
      const state = stateOf(c);
      if (state !== "offline" && state !== "cant_save" && longest >= t.gapMinutes * 60) {
        items.push({key: `gap:${c.name}`, rank: 3, severity: "warning", action: "cameras",
                    text: `${c.name} had a ${Math.round(longest / 60)} min gap today`});
      }
    });
    return items.sort((a, b) => a.rank - b.rank);
  }

  // "ok of total" figures for the four stat tiles. Missing data gives a tile
  // with value "\u2014" and a neutral tone, never a made-up number.
  function homeTiles(d) {
    const cams = (d && d.cameras) || null;           // [{name, latest, today}] or null
    const th = attentionSettings((d || {}).attention);
    const tiles = [];

    if (cams) {
      const full = diskFull(((d.storage || {}).system), d.attention);
      const states = cams.map(c => cameraState(c.latest, c.today, d.attention, {full}));
      const online = states.filter(s => s !== "offline" && s !== "none" && s !== "cant_save").length;
      const ages = cams.map(c => (c.latest || {}).age_seconds).filter(a => a != null);
      // A camera that cannot save because of the disk: say so, not "Last frame ...".
      const diskBlocked = states.some((s, i) => s === "cant_save" && (
        !((cams[i].latest || {}).save_error || {}).problem
        || cams[i].latest.save_error.problem === "disk_full"));
      tiles.push({key: "cameras", label: "Cameras online", value: `${online} of ${cams.length}`,
        sub: diskBlocked ? "Frames can't be saved: disk full"
             : ages.length ? `Last frame ${ageLabel(Math.min(...ages))}` : "No frames yet",
        pct: cams.length ? 100 * online / cams.length : null,
        tone: !cams.length ? "neutral" : online === cams.length ? "success"
              : online === 0 ? "danger" : "warning"});
      let got = 0, want = 0;
      cams.forEach(c => {
        const t = c.today || {};
        // Scheduled slots covered, not frame files: a burst morning must not
        // cover for an afternoon of nothing (on_schedule, RL-56). Older answers
        // without it fall back to the frames due, capped at what was due.
        if (t.captured != null && t.expected > 0) {
          got += t.on_schedule != null ? Math.min(t.on_schedule, t.expected) : Math.min(t.captured, t.expected);
          want += t.expected;
        }
      });
      const pct = want ? Math.min(100, Math.round(1000 * got / want) / 10) : null;
      tiles.push({key: "captured", label: "Captured today", value: pct == null ? "\u2014" : `${pct}%`,
        sub: want ? `${got.toLocaleString("en-US")} of ${want.toLocaleString("en-US")} scheduled frames` : "Nothing scheduled yet",
        pct, tone: pct == null ? "neutral" : pct >= 98 ? "success" : pct >= 80 ? "warning" : "danger"});
    } else {
      tiles.push({key: "cameras", label: "Cameras online", value: null});
      tiles.push({key: "captured", label: "Captured today", value: null});
    }

    const sys = d && d.storage ? (d.storage.system || {}) : null;
    if (sys) {
      const used = Number(sys.disk_used_pct);
      tiles.push(Number.isFinite(used)
        ? {key: "disk", label: "Disk", value: `${used}%`,
           sub: `${sys.disk_free_gb} GB free of ${sys.disk_total_gb} GB`, pct: used,
           tone: used >= th.diskPct || diskFull(sys, d.attention) ? "danger"
                 : used >= th.diskWarnPct ? "warning" : "success"}
        : {key: "disk", label: "Disk", value: "\u2014", sub: "No storage stats yet", pct: null, tone: "neutral"});
    } else {
      tiles.push({key: "disk", label: "Disk", value: null});
    }

    if (d && d.builds) {
      const total = d.builds.built + d.builds.failed;
      const last = (d.builds.builds || [])[0];
      let sub = d.builds.recorded ? "No builds in 7 days" : "None recorded yet";
      if (last) {
        sub = `Last: ${last.kind}, ${lengthLabel(last.seconds)}${last.ok ? "" : ", failed"}`;
      }
      tiles.push({key: "builds", label: "Builds, last 7 days",
        value: total ? `${d.builds.built} of ${total}` : "\u2014", sub,
        pct: total ? 100 * d.builds.built / total : null,
        tone: !total ? "neutral" : d.builds.failed === 0 ? "success"
              : last && !last.ok ? "danger" : "warning"});
    } else {
      tiles.push({key: "builds", label: "Builds, last 7 days", value: null});
    }
    return tiles;
  }

  // The Latest builds table: the newest `limit` video files (by built_at), plus
  // failed builds from the history that happened after the oldest of them, in
  // time order, newest first. Failures are never counted against the limit:
  // dropping one to make room would hide the thing that most needs a look.
  function buildRows(videos, history, limit) {
    const n = limit || 6;
    const files = (videos || []).map(v => ({kind: "video", at: parseWhen(v.built_at), video: v}))
      .filter(r => Number.isFinite(r.at))
      .sort((a, b) => b.at - a.at).slice(0, n);
    const since = files.length >= n ? files[files.length - 1].at : -Infinity;
    const failed = (history || []).filter(b => b && b.ok === false)
      .map(b => ({kind: "failed", at: parseWhen(b.finished_at), build: b}))
      .filter(r => Number.isFinite(r.at) && r.at >= since);
    return files.concat(failed).sort((a, b) => b.at - a.at);
  }

  // "2 h 27 min", "45 min", "40 s" for the Build nights panel; "—" when unknown.
  function nightDuration(sec) {
    if (typeof sec !== "number" || !Number.isFinite(sec) || sec < 0) return "—";
    if (sec < 90) return `${Math.round(sec)} s`;
    const mins = Math.round(sec / 60);
    if (mins < 60) return `${mins} min`;
    return `${Math.floor(mins / 60)} h ${String(mins % 60).padStart(2, "0")} min`;
  }

  // Build nights panel (RL-36): the server's `nights` (newest first) as rows. The
  // bar is scaled to the longest night shown, never below 2% so a short night is
  // still visible; a night with no recorded duration has no bar. Status comes from
  // ok: true -> "ok", false -> "failed", anything else -> "unknown" (no history line).
  const NIGHT_ROWS = 7;
  const NIGHT_ENCODERS = {h264_vaapi: "encoded on the GPU", libx264: "encoded in software",
                          mixed: "encoded on the GPU and in software"};
  function nightRows(nights, limit) {
    const n = limit || NIGHT_ROWS;
    const shown = (Array.isArray(nights) ? nights : [])
      .filter(x => x && typeof x === "object" && typeof x.date === "string")
      .sort((a, b) => (a.date < b.date ? 1 : a.date > b.date ? -1 : 0)).slice(0, n);
    const secs = x => (typeof x.seconds === "number" && Number.isFinite(x.seconds) && x.seconds >= 0
      ? x.seconds : null);
    const longest = Math.max(0, ...shown.map(x => secs(x) || 0));
    return shown.map(x => {
      const s = secs(x);
      const status = x.ok === true ? "ok" : x.ok === false ? "failed" : "unknown";
      return {
        date: x.date,
        dateLabel: shortDate(x.date),
        seconds: s,
        pct: s === null || !longest ? 0 : Math.max(2, Math.round(1000 * s / longest) / 10),
        duration: nightDuration(s),
        status,
        statusLabel: status === "ok" ? "OK" : status === "failed" ? "Failed" : "—",
        reason: status === "failed" ? String(x.reason || "") : "",
        // Which encoder made the night's videos (RL-45); empty for nights from before it was recorded.
        encoderLabel: Object.prototype.hasOwnProperty.call(NIGHT_ENCODERS, x.encoder) ? NIGHT_ENCODERS[x.encoder] : "",
        retries: (Array.isArray(x.retries) ? x.retries : []).filter(r => r && typeof r.label === "string")
          .map(r => ({label: r.label, ok: r.ok === true,
                      text: `retried ${shortDate(r.label)} ${r.ok === true ? "✓" : "✗"}`})),
      };
    });
  }

  // The next `n` days with anything expected, from /api/forecast's days.
  function noteworthyDays(days, n) {
    return (days || []).filter(d => d.events && d.events.length).slice(0, n || 4);
  }

  // The "when" half of the coming-up footer: "00:10", "when the night ends", or
  // null when the server did not say.
  function nextBuildLabel(schedule) {
    if (!schedule) return null;
    const total = Number(schedule.cameras) || 0, night = Number(schedule.night_cameras) || 0;
    if (total > 0 && night === total) return "when the night ends";
    if (!schedule.daily_build_at) return null;
    return night > 0 ? `${schedule.daily_build_at} (night cameras: when the night ends)`
                     : schedule.daily_build_at;
  }

  // Storage panel: the four parts of the stacked bar, each with its share of
  // their sum. Zero-size parts stay in the list (the legend still names them).
  function storageSegments(system) {
    const s = system || {};
    const parts = [
      {key: "daily", label: "Daily videos", gb: Number(s.daily_video_gb_total) || 0},
      {key: "yearly", label: "Yearly frames", gb: Number(s.yearly_frames_gb) || 0},
      {key: "snapshots", label: "Snapshots", gb: Number(s.snapshots_gb) || 0},
      {key: "events", label: "Event clips", gb: Number(s.events_gb_total) || 0},
    ];
    const total = parts.reduce((t, p) => t + p.gb, 0);
    return parts.map(p => Object.assign({}, p, {pct: total ? 100 * p.gb / total : 0}));
  }

  // ---- Forecast (P3-8) -----------------------------------------------------
  // "60% chance of rain": the APIs' number is the chance of precipitation; a
  // storm's says "rain" so it never reads as "60% chance of a storm".
  function chanceLabel(ev) {
    if (ev == null || ev.probability == null) return "";
    return `${ev.probability}% chance of ${ev.probability_of || "precipitation"}`;
  }

  // Consecutive days with no events become one run. Input: the forecast's days
  // (each {date: "YYYY-MM-DD", events: []}); output: items in order, either
  // {type: "day", day} or {type: "quiet", from, to, count} (dates ISO).
  function collapseQuietDays(days) {
    const out = [];
    (days || []).forEach(day => {
      if ((day.events || []).length) { out.push({type: "day", day}); return; }
      const last = out[out.length - 1];
      if (last && last.type === "quiet") { last.to = day.date; last.count += 1; }
      else out.push({type: "quiet", from: day.date, to: day.date, count: 1});
    });
    return out;
  }

  function shortDate(iso) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso || "");
    return m ? `${MONTH_NAMES[parseInt(m[2], 10) - 1]} ${parseInt(m[3], 10)}` : String(iso || "");
  }

  // "Nothing expected · Dec 6 – Dec 15" (one day: "Nothing expected · Dec 6").
  function quietRunLabel(run) {
    const a = shortDate(run.from), b = shortDate(run.to);
    return "Nothing expected · " + (run.count > 1 ? `${a} – ${b}` : a);
  }

  // The forecast's "weather tagging is off" notice is the one warning that
  // points at a setting, so the page gives it a button to that setting.
  function isWeatherOffWarning(text) {
    return typeof text === "string" && text.startsWith("Weather tagging is off");
  }

  // ---- Storage (verdict tone) ------------------------------------------------
  // A healthy runway is success, never the accent. A short runway warns.
  function storageTone(forecast) {
    const f = forecast || {};
    if (f.verdict === "shortage") return "danger";
    if (f.verdict === "excess") return "success";
    const days = Number(f.runway_days);
    if (Number.isFinite(days)) {
      if (days < 14) return "danger";
      if (days < 60) return "warning";
    }
    return "success";
  }

  // ---- Videos --------------------------------------------------------------
  const MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                       "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  // Daily/event labels start with YYYY-MM-DD. Returns [{year, months:
  // [{month: "01".."12"|"00", name, videos}]}] in first-seen order.
  function groupByYearMonth(videos) {
    const years = new Map();
    videos.forEach(v => {
      const m = /^(\d{4})-(\d{2})/.exec(v.label);
      const year = m ? m[1] : "Other";
      const month = m ? m[2] : "00";
      if (!years.has(year)) years.set(year, new Map());
      const months = years.get(year);
      if (!months.has(month)) months.set(month, []);
      months.get(month).push(v);
    });
    return [...years.entries()].map(([year, months]) => ({
      year,
      count: [...months.values()].reduce((n, arr) => n + arr.length, 0),
      months: [...months.entries()].map(([month, vids]) => ({
        month,
        name: month === "00" ? "Undated" : MONTH_NAMES[parseInt(month, 10) - 1],
        videos: vids,
      })),
    }));
  }

  // Event clips are named <date>_<tag>[-<n>] (n = 2nd, 3rd span of that tag on
  // the day); an optional _HHMM start time is accepted too. Tags may contain
  // hyphens (full-moon), which is why the numeric suffix is matched last.
  function parseEventLabel(label) {
    const m = /^(\d{4}-\d{2}-\d{2})_([a-z]+(?:-[a-z]+)*)(?:-(\d+))?(?:_(\d{2})(\d{2}))?$/.exec(label || "");
    if (!m) return null;
    return {
      date: m[1],
      tag: m[2],
      index: m[3] ? Number(m[3]) : 1,
      time: m[4] ? m[4] + ":" + m[5] : null,
    };
  }

  // "Storm · 14:32" (time when the file name carries one), else "Storm · Dec 6";
  // a second span of the same tag that day reads "Storm 2 · Dec 6". null when
  // the label is not an event clip name (the caller shows the raw label).
  function formatEventLabel(label) {
    const p = parseEventLabel(label);
    if (!p) return null;
    const name = p.tag.replace(/-/g, " ");
    const tag = name.charAt(0).toUpperCase() + name.slice(1) + (p.index > 1 ? ` ${p.index}` : "");
    return `${tag} \u00b7 ${p.time || shortDate(p.date)}`;
  }


  // ---- Videos gallery (RL-25) -----------------------------------------------
  // Everything the Videos view decides without a page: the URL hash, the query
  // it sends, how a page of results is laid out in month sections, the player's
  // clock and event spans, and which video comes before or after another.
  const VIDEO_TYPES = ["daily", "yearly", "events"];
  const VIDEO_TYPE_FILTERS = ["all"].concat(VIDEO_TYPES);
  const VIDEO_PAGE_SIZES = [24, 48, 96];
  const DEFAULT_VIDEO_FILTERS = {type: "all", camera: "", tag: "", when: "newest", page: 1, per: 48};
  const FULL_MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July",
                            "August", "September", "October", "November", "December"];
  const DAY_ABBR = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const NAME_RE = /^[A-Za-z0-9_-]+$/;
  const TAG_RE = /^[a-z]+(?:-[a-z]+)*$/;
  const LABEL_RE = /^[A-Za-z0-9_-]+$/;
  const WHEN_RE = /^(?:newest|\d{4}|\d{4}-(?:0[1-9]|1[0-2]))$/;

  // "#videos?type=daily&camera=front-yard&when=2026-11&page=2&v=front-yard/daily/2026-11-08"
  // -> {filters, v}; null when the hash is not the Videos view. Anything that does
  // not validate falls back to its default, never to a guess.
  function parseVideosHash(hash) {
    const m = /^#videos(?:\?(.*))?$/.exec(hash || "");
    if (!m) return null;
    const params = new URLSearchParams(m[1] || "");
    const f = Object.assign({}, DEFAULT_VIDEO_FILTERS);
    const type = params.get("type");
    if (VIDEO_TYPE_FILTERS.includes(type)) f.type = type;
    const camera = params.get("camera");
    if (camera && NAME_RE.test(camera)) f.camera = camera;
    const tag = params.get("tag");
    if (tag && TAG_RE.test(tag)) f.tag = tag;
    const when = params.get("when");
    if (when && WHEN_RE.test(when)) f.when = when;
    const page = Number(params.get("page"));
    if (Number.isInteger(page) && page >= 1 && page <= 100000) f.page = page;
    const per = Number(params.get("per"));
    if (VIDEO_PAGE_SIZES.includes(per)) f.per = per;
    return {filters: f, v: parseVideoKey(params.get("v"))};
  }

  // "front-yard/daily/2026-11-08" -> {camera, type, label}, or null.
  function parseVideoKey(text) {
    const parts = String(text || "").split("/");
    if (parts.length !== 3) return null;
    const [camera, type, label] = parts;
    if (!NAME_RE.test(camera) || !VIDEO_TYPES.includes(type) || !LABEL_RE.test(label)) return null;
    return {camera, type, label};
  }
  function videoKey(v) { return `${v.camera}/${v.type}/${v.label}`; }

  // The inverse: only what differs from the defaults is written, so the plain
  // gallery is just "#videos".
  function videosHash(filters, v) {
    const f = Object.assign({}, DEFAULT_VIDEO_FILTERS, filters || {});
    const params = [];
    for (const key of ["type", "camera", "tag", "when", "page", "per"]) {
      if (f[key] !== DEFAULT_VIDEO_FILTERS[key] && f[key] !== "" && f[key] != null) {
        params.push(`${key}=${encodeURIComponent(f[key])}`);
      }
    }
    if (v && v.camera && v.type && v.label) params.push(`v=${videoKey(v)}`);
    return "#videos" + (params.length ? "?" + params.join("&") : "");
  }

  // The retired view hashes (#daily, #yearly, #events) keep working as links.
  function legacyVideosHash(hash) {
    const m = /^#(daily|yearly|events)$/.exec(hash || "");
    return m ? `#videos?type=${m[1]}` : null;
  }

  // The query string for GET /api/videos. Always carries type, page and per, so
  // the server answers in its paged form.
  function videosQuery(filters) {
    const f = Object.assign({}, DEFAULT_VIDEO_FILTERS, filters || {});
    const q = new URLSearchParams();
    q.set("type", f.type);
    if (f.camera) q.set("camera", f.camera);
    if (f.tag) q.set("tag", f.tag);
    q.set("when", f.when);
    q.set("page", String(f.page));
    q.set("per", String(f.per));
    return q.toString();
  }

  // "Showing 1-48 of 207" (an en dash), or "No videos" for an empty result.
  function showingLabel(total, page, per) {
    if (!total) return "No videos";
    const from = (page - 1) * per + 1;
    return `Showing ${from}–${Math.min(total, page * per)} of ${total}`;
  }

  // Page buttons: always the first, the last and the neighbours of the current
  // page; a gap shows as null.  [1, null, 4, 5, 6, null, 9]
  function pageList(page, pages) {
    const want = new Set([1, pages, page - 1, page, page + 1]);
    const out = [];
    let last = 0;
    for (let n = 1; n <= pages; n++) {
      if (!want.has(n)) continue;
      if (n - last > 1) out.push(null);
      out.push(n);
      last = n;
    }
    return out;
  }

  function monthLabel(ym) {
    const m = /^(\d{4})-(\d{2})$/.exec(ym || "");
    return m ? `${FULL_MONTH_NAMES[parseInt(m[2], 10) - 1]} ${m[1]}` : String(ym || "");
  }

  // "Sun, Nov 8" for a card; a yearly video is just its year.
  function cardDate(item) {
    if (item.type === "yearly") return String(item.label);
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(item.date || item.label || "");
    if (!m) return String(item.label);
    const day = DAY_ABBR[new Date(Date.UTC(+m[1], +m[2] - 1, +m[3])).getUTCDay()];
    return `${day}, ${MONTH_NAMES[+m[2] - 1]} ${+m[3]}`;
  }

  // "Sunday, 8 November 2026" for the player's title.
  function longDate(item) {
    if (item.type === "yearly") return String(item.label);
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(item.date || item.label || "");
    if (!m) return String(item.label);
    const names = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
    const day = names[new Date(Date.UTC(+m[1], +m[2] - 1, +m[3])).getUTCDay()];
    return `${day}, ${+m[3]} ${FULL_MONTH_NAMES[+m[2] - 1]} ${m[1]}`;
  }

  // Tags whose label is not just the tag with its first letter capitalised.
  // `manual` is an on-demand event (RL-50); the tag itself stays `manual`.
  const TAG_TITLES = {manual: "On-demand"};

  function tagTitle(tag) {
    if (Object.prototype.hasOwnProperty.call(TAG_TITLES, tag)) return TAG_TITLES[tag];
    const name = String(tag || "").replace(/-/g, " ");
    return name.charAt(0).toUpperCase() + name.slice(1);
  }

  // The line under an event card, from what events.jsonl recorded for the clip:
  // "Storm · 17:35–17:45". Nothing for a video that is not an event clip;
  // a clip the index has no entry for falls back to its tag, then its file name.
  function cardTagLine(item) {
    if (!item || item.type !== "events") return null;
    const ev = item.event;
    if (ev && ev.tag) {
      const span = ev.start && ev.end ? ` · ${ev.start}–${ev.end}` : "";
      return tagTitle(ev.tag) + span;
    }
    return item.tag ? tagTitle(item.tag) : formatEventLabel(item.label);
  }

  // The "When" select: Newest first, then each year (the whole year, then its
  // months) with counts from the server's facets. The current choice is kept in
  // the list even when nothing matches it any more.
  function whenOptions(facets, current) {
    const f = facets || {};
    const groups = [{label: "", options: [{value: "newest", label: "Newest first"}]}];
    const months = f.months || [];
    const seen = new Set(["newest"]);
    (f.years || []).forEach(y => {
      const options = [{value: y.year, label: `All of ${y.year} \u00b7 ${y.count}`}];
      seen.add(y.year);
      months.filter(m => m.ym.slice(0, 4) === y.year).forEach(m => {
        options.push({value: m.ym, label: `${FULL_MONTH_NAMES[parseInt(m.ym.slice(5), 10) - 1]} \u00b7 ${m.count}`});
        seen.add(m.ym);
      });
      groups.push({label: y.year, options});
    });
    if (current && !seen.has(current)) {
      groups.push({label: "", options: [{value: current, label: current.length === 4 ? current : monthLabel(current)}]});
    }
    return groups;
  }

  // Month sections for one page: real videos plus failed-build cards, newest
  // first (a card with no video sits among the days around it). Returns
  // [{ym, label, cards: [{kind: "video"|"failed", ...}]}].
  function monthSections(items, failed) {
    const cards = (items || []).map(v => ({kind: "video", date: v.date, camera: v.camera, item: v}))
      .concat((failed || []).map(f => ({kind: "failed", date: f.date, camera: f.camera, failed: f})));
    cards.sort((a, b) => (a.date < b.date ? 1 : a.date > b.date ? -1
      : a.camera < b.camera ? -1 : a.camera > b.camera ? 1 : 0));
    const sections = [];
    for (const card of cards) {
      const ym = String(card.date).slice(0, 7);
      let sec = sections[sections.length - 1];
      if (!sec || sec.ym !== ym) {
        sec = {ym, label: monthLabel(ym), cards: []};
        sections.push(sec);
      }
      sec.cards.push(card);
    }
    return sections;
  }

  // Days of the year the yearly card counts against: all of a past year, the
  // days elapsed so far for the current one.
  function yearDays(year, today) {
    const y = Number(year);
    const leap = (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0;
    const total = leap ? 366 : 365;
    const t = today || new Date();
    if (y !== t.getFullYear()) return {total, through: total, partial: y > t.getFullYear()};
    const start = Date.UTC(y, 0, 1);
    const now = Date.UTC(t.getFullYear(), t.getMonth(), t.getDate());
    return {total, through: Math.round((now - start) / 86400000) + 1, partial: true};
  }

  // Hover scrub: pointer position across the card (0..1) -> which of the
  // sprite's 12 frames, and the CSS background-position (percent) that shows it.
  const SPRITE_FRAMES = 12;
  function spriteFrame(fraction, frames) {
    const n = frames || SPRITE_FRAMES;
    const f = Number.isFinite(fraction) ? Math.min(1, Math.max(0, fraction)) : 0;
    return Math.min(n - 1, Math.floor(f * n));
  }
  function spritePosition(index, frames) {
    const n = frames || SPRITE_FRAMES;
    return n <= 1 ? 0 : Math.round((index / (n - 1)) * 10000) / 100;
  }

  // ---- Player: clock readout and event spans --------------------------------
  // A <name>.frames.json holds {v: 1, times: [seconds since local midnight, one
  // per frame, in video order]}. Anything else is treated as "no clock".
  function validFrames(data) {
    if (!data || data.v !== 1 || !Array.isArray(data.times) || !data.times.length) return null;
    return data.times.every(t => Number.isInteger(t) && t >= 0) ? data.times : null;
  }

  // The frame on screen at `currentTime`: the video's frames are spread evenly over
  // its length, so position / length picks the index. null when unknowable.
  function frameIndexAt(count, currentTime, duration) {
    if (!count || !(duration > 0) || !Number.isFinite(currentTime)) return null;
    const i = Math.floor((Math.max(0, currentTime) / duration) * count);
    return Math.min(count - 1, Math.max(0, i));
  }

  // "11:02" for a time in seconds since midnight (a night-mode clip's frames
  // after midnight wrap round the clock).
  function clockText(seconds) {
    const s = ((Math.floor(seconds) % 86400) + 86400) % 86400;
    return String(Math.floor(s / 3600)).padStart(2, "0") + ":" + String(Math.floor((s % 3600) / 60)).padStart(2, "0");
  }

  function clockAt(times, currentTime, duration) {
    const i = frameIndexAt(times && times.length, currentTime, duration);
    return i == null ? null : clockText(times[i]);
  }

  function hhmmSeconds(text) {
    const m = /^(\d{1,2}):(\d{2})$/.exec(text || "");
    return m ? +m[1] * 3600 + +m[2] * 60 : null;
  }

  // Where each event span sits on the timeline: {tag, left, width} as fractions
  // of the video's length. A span is clamped to the first and last frame the
  // video has; one that lies wholly outside that range is left out.
  function eventBars(spans, times) {
    const n = times ? times.length : 0;
    if (!n) return [];
    const out = [];
    for (const span of spans || []) {
      const start = hhmmSeconds(span.start), end = hhmmSeconds(span.end);
      if (start == null || end == null || end < start) continue;
      let first = -1, last = -1;
      for (let i = 0; i < n; i++) {
        if (times[i] >= start && first < 0) first = i;
        if (times[i] <= end + 59) last = i;      // the span's last minute is inclusive
      }
      if (first < 0 || last < first) continue;
      out.push({tag: span.tag, start: span.start, end: span.end,
                left: first / n, width: (last - first + 1) / n});
    }
    return out;
  }

  // The (up to) `size` videos of the same camera and type around `current`, in
  // date order, for the player's strip of nearby days. Near either end the window
  // slides so it stays full.
  function nearbyVideos(videos, current, size) {
    const n = size || 7;
    const same = (videos || []).filter(v => v.camera === current.camera && v.type === current.type)
      .sort((a, b) => (a.label < b.label ? -1 : a.label > b.label ? 1 : 0));
    const at = same.findIndex(v => v.label === current.label);
    if (at < 0) return [];
    let from = Math.max(0, at - Math.floor(n / 2));
    from = Math.max(0, Math.min(from, same.length - n));
    return same.slice(from, from + n);
  }

  // Walking the filtered list from the player. The list is newest first, so
  // "older" is the next index; past either end of a page the walk continues on
  // the neighbouring page ({index: "last"} = that page's last item). null at the
  // very ends of the whole list.
  function stepPlan(pos, dir) {
    const older = dir === "older";
    if (older) {
      if (pos.index + 1 < pos.count) return {page: pos.page, index: pos.index + 1};
      return pos.page < pos.pages ? {page: pos.page + 1, index: 0} : null;
    }
    if (pos.index > 0) return {page: pos.page, index: pos.index - 1};
    return pos.page > 1 ? {page: pos.page - 1, index: "last"} : null;
  }

  // "0:42 · 412 MB · built Dec 6 00:12" for the player's meta line.
  function playerMeta(item, frameCount, now) {
    const parts = [];
    if (item.duration_s != null) parts.push(lengthLabel(item.duration_s));
    const n = frameCount || (item.event && item.event.frames) || null;
    if (n) parts.push(`${n.toLocaleString("en-US")} frames`);
    parts.push(`${item.size_mb} MB`);
    if (item.built_at) parts.push("built " + builtLabel(parseWhen(item.built_at), now == null ? Date.now() : now));
    return parts.join(" · ");
  }

  // ---- Manual events and pause (RL-42) -------------------------------------
  // Epoch seconds from /api/control, shown on the viewer's clock as HH:MM.
  const MANUAL_DURATIONS = [5, 15, 30, 60, 120];

  function clockLabel(epochSeconds) {
    const d = new Date(epochSeconds * 1000);
    return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
  }

  // The duration buttons: the fixed set, hidden above the configured maximum.
  function manualDurations(maxMinutes) {
    const max = Number.isInteger(maxMinutes) && maxMinutes > 0 ? maxMinutes : 240;
    return MANUAL_DURATIONS.filter(m => m <= max);
  }

  function minutesLeft(event, nowSeconds) {
    return Math.max(0, Math.ceil((event.expires - nowSeconds) / 60));
  }

  // "On-demand · until 14:35", for the Home panel and Capture health.
  function manualLine(events) {
    if (!events || !events.length) return null;
    const until = Math.max.apply(null, events.map(e => e.expires));
    return "On-demand \u00b7 until " + clockLabel(until);
  }

  // What one event says about itself: starting / waiting for capture / active.
  function manualEventState(event) {
    if (event.state === "waiting") return "waiting for capture";
    if (event.state === "starting" || event.applied == null) return "starting\u2026";
    return "running";
  }

  // The Tag dropdown's options, built from what the server allows (GET
  // /api/control event_tags), never from a list of our own. `manual` is first.
  function eventTagOptions(tags) {
    const list = Array.isArray(tags) && tags.length ? tags : ["manual"];
    return list.map(t => ({value: t, label: tagTitle(t)}));
  }

  // What the Home panel says after a start: the length clamp, and any camera left
  // out (opted out of events, or already in an event).
  function eventStartedMessage(data, maxMinutes) {
    let text = data && data.clamped
      ? `Event started (shortened to the ${maxMinutes}-minute limit).` : "Event started.";
    const skipped = (data && data.skipped) || [];
    const busy = Object.keys((data && data.busy) || {});
    if (skipped.length) text += ` Left out (events off): ${skipped.join(", ")}.`;
    if (busy.length) text += ` Left out (already in an event): ${busy.join(", ")}.`;
    return text;
  }

  function manualEventCameras(event) {
    return event.cameras == null ? "all cameras" : event.cameras.join(", ");
  }

  // "Paused \u00b7 resumes 18:00" (or just "Paused" when it has no end).
  function pauseLabel(pause) {
    if (!pause) return null;
    return pause.until ? "Paused \u00b7 resumes " + clockLabel(pause.until) : "Paused";
  }

  // The minutes field: a whole number from 1 to the maximum, else null.
  function parseManualMinutes(text, maxMinutes) {
    if (!/^\d{1,4}$/.test(String(text).trim())) return null;
    const n = parseInt(text, 10);
    return n >= 1 && n <= maxMinutes ? n : null;
  }

  // ---- "What's new" banner (RL-59) -------------------------------------------
  // The pure parts. The DOM is built in app.js with textContent only.
  const WHATS_NEW_SEEN_KEY = "reolapse.whatsNewSeen";

  // Show only when the server says so and this browser has not dismissed THIS version.
  function shouldShowWhatsNew(data, seen) {
    return !!data && data.show === true && typeof data.version === "string"
      && data.version !== "" && seen !== data.version
      && Array.isArray(data.sections) && data.sections.length > 0;
  }

  function whatsNewHeadline(data) {
    return `Updated to ${data.version}` + (data.previous ? ` from ${data.previous}` : "")
      + " — see what's new";
  }

  // Only links into this project's own GitHub pages (the wiki, issues, releases)
  // become clickable; any other target is shown as its label, as plain text.
  const WHATS_NEW_LINK_PREFIX = "https://github.com/SeriesOfTubez/reolapse/";
  function safeChangelogHref(href) {
    const h = String(href == null ? "" : href);
    return h.startsWith(WHATS_NEW_LINK_PREFIX) && !/[\s"'<>\\]/.test(h) ? h : null;
  }

  // Split a changelog line into text / strong / code / link runs: **bold**,
  // `code` and [label](url). Returns plain strings in parts, never markup, so the
  // caller can only put them in with textContent (and a link's href, which
  // safeChangelogHref has already limited to this project's GitHub). An
  // unmatched marker stays literal text.
  function inlineParts(text) {
    const parts = [];
    const re = /\*\*([^*]+)\*\*|`([^`]+)`|\[([^\]]+)\]\(([^)\s]+)\)/g;
    const src = String(text == null ? "" : text);
    let last = 0, m;
    while ((m = re.exec(src)) !== null) {
      if (m.index > last) parts.push({kind: "text", text: src.slice(last, m.index)});
      if (m[1] !== undefined) parts.push({kind: "strong", text: m[1]});
      else if (m[2] !== undefined) parts.push({kind: "code", text: m[2]});
      else {
        const href = safeChangelogHref(m[4]);
        parts.push(href ? {kind: "link", text: m[3], href} : {kind: "text", text: m[3]});
      }
      last = re.lastIndex;
    }
    if (last < src.length) parts.push({kind: "text", text: src.slice(last)});
    return parts;
  }

  return {
    MANUAL_DURATIONS, clockLabel, manualDurations, minutesLeft, manualLine, manualEventState,
    manualEventCameras, pauseLabel, parseManualMinutes, eventTagOptions, eventStartedMessage,
    cfgGet, cfgSet, cfgDelete,
    ACCENT_HEX, LEGACY_ACCENTS, DEFAULT_ACCENT, resolveAccent,
    migrateConfig, snapshotConfig, changedPaths, isDirty, dirtyCount, dirtyLabel,
    compactChildren, saveDisabled,
    DOCS_BASE, CONFIG_SECTIONS, DEFAULT_SECTION, isSectionId, sectionFromHash, hashForSection, docsUrl,
    knownRule, ruleVisible, splitHint,
    STORM_SENSITIVITY_PRESETS, WIND_SENSITIVITY_PRESETS, SNOW_SENSITIVITY_PRESETS,
    VIDEO_QUALITY_PRESETS,
    effectiveTags, windGustMin, wouldRecord, tagIconName,
    APPLIES, normalizePath, appliesFor, appliesTag, changedFields, classifyChanges,
    restartServices, restartCue, needsCaptureConfirm,
    CAPTURE_CONFIRM_TIMEOUT_MS, captureConfirm, savedMessage,
    sectionTagPlan, NOW_TAG, SECTION_TAG_MIN_FIELDS,
    TOAST_MS, toastPlan, NAV_ITEMS, VIDEO_VIEWS, isVideoView, shouldAutoplay,
    ATTENTION, ATTENTION_LIMITS, attentionSettings, GAP_BADGE_SECONDS, HOME_POLL_MS, CAMERA_STATE_LABELS, CAMERA_STATE_TONES,
    cameraState, diskFull, heavyDayWarning, dayLevel, ageLabel, lengthLabel, parseWhen, builtLabel,
    attentionItems, homeTiles, buildRows, nightRows, nightDuration, NIGHT_ROWS, noteworthyDays, nextBuildLabel, storageSegments,
    chanceLabel, collapseQuietDays, shortDate, quietRunLabel, isWeatherOffWarning, storageTone,
    formatEventLabel,
    presetCurrentValues, matchPresetIndex,
    MONTH_NAMES, groupByYearMonth, parseEventLabel,
    VIDEO_TYPES, VIDEO_TYPE_FILTERS, VIDEO_PAGE_SIZES, DEFAULT_VIDEO_FILTERS, SPRITE_FRAMES,
    parseVideosHash, parseVideoKey, videoKey, videosHash, legacyVideosHash, videosQuery,
    showingLabel, pageList, whenOptions, monthLabel, cardDate, longDate, tagTitle, cardTagLine, monthSections,
    yearDays, spriteFrame, spritePosition, validFrames, frameIndexAt, clockText, clockAt,
    eventBars, nearbyVideos, stepPlan, playerMeta,
    WHATS_NEW_SEEN_KEY, shouldShowWhatsNew, whatsNewHeadline, inlineParts, safeChangelogHref,
  };
}));
