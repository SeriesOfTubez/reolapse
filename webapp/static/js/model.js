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

  // ---- Slider presets ------------------------------------------------------
  // The slider's position is derived by matching the config's raw numbers
  // against a preset table; nothing about the choice itself is stored.
  const STORM_SENSITIVITY_PRESETS = [
    {name: "Conservative",
     blurb: "Only severe storms. Few false alarms, but pop-up storms will be missed.",
     values: {"events.storm_cape_min": 1500, "events.storm_precip_mm": 0.5, "events.storm_gust_kmh": 80}},
    {name: "Balanced",
     blurb: "Catches most real storms without tagging ordinary rain.",
     values: {"events.storm_cape_min": 800, "events.storm_precip_mm": 0.1, "events.storm_gust_kmh": 60}},
    {name: "Aggressive",
     blurb: "Catches weak and pop-up storms; expect some heavy showers tagged as storms.",
     values: {"events.storm_cape_min": 400, "events.storm_precip_mm": 0.1, "events.storm_gust_kmh": 45}},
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
    migrateConfig, snapshotConfig, changedPaths, isDirty,
    STORM_SENSITIVITY_PRESETS, SNOW_SENSITIVITY_PRESETS, VIDEO_QUALITY_PRESETS,
    presetCurrentValues, matchPresetIndex,
    MONTH_NAMES, groupByYearMonth, parseEventLabel,
  };
}));
