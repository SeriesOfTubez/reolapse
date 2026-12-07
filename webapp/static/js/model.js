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

  // The footer line for a save: short, with a restart named only if needed.
  function savedMessage(restartNeeded, confirm) {
    const restart = (restartNeeded || []).length
      ? ` · restart needed for: ${restartNeeded.join(", ")}` : "";
    if (confirm && confirm.done && confirm.ok) {
      return {cls: "ok", text: `Saved · capture applied it at ${confirm.at}${restart}`};
    }
    if (confirm && confirm.done) {
      return {cls: "error", text: `Saved, but capture hasn't picked it up after `
        + `${CAPTURE_CONFIRM_TIMEOUT_MS / 1000} s. Is reolapse-capture running?${restart}`};
    }
    return {cls: "ok", text: restart ? `Saved${restart}` : "Saved."};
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

  return {
    cfgGet, cfgSet, cfgDelete,
    ACCENT_HEX, LEGACY_ACCENTS, DEFAULT_ACCENT, resolveAccent,
    migrateConfig, snapshotConfig, changedPaths, isDirty, dirtyCount, dirtyLabel,
    DOCS_BASE, CONFIG_SECTIONS, DEFAULT_SECTION, isSectionId, sectionFromHash, hashForSection, docsUrl,
    knownRule, ruleVisible, splitHint,
    STORM_SENSITIVITY_PRESETS, WIND_SENSITIVITY_PRESETS, SNOW_SENSITIVITY_PRESETS,
    VIDEO_QUALITY_PRESETS,
    effectiveTags, windGustMin, wouldRecord, tagIconName,
    CAPTURE_CONFIRM_TIMEOUT_MS, captureConfirm, savedMessage,
    presetCurrentValues, matchPresetIndex,
    MONTH_NAMES, groupByYearMonth, parseEventLabel,
  };
}));
