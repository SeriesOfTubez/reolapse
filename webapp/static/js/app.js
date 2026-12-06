// Pure logic (config get/set, dirty diff, presets, accent map, label parsing)
// lives in model.js so `node --test` can exercise it; this file is the DOM.
const M = window.ReoModel;

let state = { videos: [], cameras: [], camera: null, type: "daily",
              lastVideoView: "daily", current: null,
              configTab: "app", configCameraIndex: 0,
              cfgSnapshot: null };

// Builds an element without ever parsing markup: props.class / props.text set
// className / textContent, anything else becomes an attribute, and string
// children become text nodes. Server and config text (camera names, labels,
// errors, forecast text) must go through this or textContent, never innerHTML.
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  if (props) {
    Object.entries(props).forEach(([k, v]) => {
      if (v == null || v === false) return;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else el.setAttribute(k, v === true ? "" : v);
    });
  }
  kids.flat().forEach(k => { if (k != null && k !== false) el.append(k); });
  return el;
}

// Hint text with the two bits of inline markup a hint ever needs, written as
// `code` and **strong** and turned into elements here, so a hint is never
// parsed as HTML (a hint that mentions <name> shows <name>).
function richText(parent, text) {
  String(text).split(/(`[^`]+`|\*\*[^*]+\*\*)/).forEach(part => {
    if (!part) return;
    if (part.length > 2 && part.startsWith("`") && part.endsWith("`")) {
      parent.append(h("code", {text: part.slice(1, -1)}));
    } else if (part.length > 4 && part.startsWith("**") && part.endsWith("**")) {
      parent.append(h("strong", {text: part.slice(2, -2)}));
    } else {
      parent.append(part);
    }
  });
  return parent;
}

// Inline stroke icons, built with DOM calls only (no markup parsing, no icon
// library, CSP-safe). Always decorative: aria-hidden, with visible text beside it.
const SVG_NS = "http://www.w3.org/2000/svg";
const ICON_PATHS = {
  // a cloud outline shared by three of the icons
  "wind-cloud": ["M17.5 12a4.5 4.5 0 0 0-8.7-1.5A3.5 3.5 0 0 0 6.5 14H9",
                 "M3 18h10a2.5 2.5 0 1 1-2.5 2.5", "M3 21.5h6"],
  "cloud-bolt": ["M17.5 15a4.5 4.5 0 0 0-1-8.9 6 6 0 0 0-11.4 1.9A4 4 0 0 0 6 15",
                 "M13 12l-3 5h4l-3 5"],
  "snowflake": ["M12 2v20", "M4.9 7l14.2 10", "M19.1 7L4.9 17",
                "M9.5 3.5L12 6l2.5-2.5", "M9.5 20.5L12 18l2.5 2.5"],
  "moon": ["M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"],
  "camera": ["M3 8a2 2 0 0 1 2-2h2l1.5-2h7L17 6h2a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z",
             "M12 17a4 4 0 1 0 0-8 4 4 0 0 0 0 8z"],
};

function icon(name) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "16");
  svg.setAttribute("height", "16");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  svg.setAttribute("class", `ico ico-${name}`);
  (ICON_PATHS[name] || []).forEach(d => {
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    svg.appendChild(path);
  });
  return svg;
}

// Bulma wants a <select> wrapped in div.select; every select in the UI goes
// through this so the wrapper (and its size) is decided in one place.
function selectWrap(select, extraClass) {
  return h("div", {class: "select is-small" + (extraClass ? " " + extraClass : "")}, select);
}

async function load() {
  const res = await fetch("/api/videos");
  const data = await res.json();
  state.videos = data.videos;
  if (data.version) {
    const v = document.getElementById("version");
    if (v) {
      v.textContent = "v" + data.version;
      v.href = `https://github.com/SeriesOfTubez/reolapse/releases/tag/v${data.version}`;
    }
  }

  const warnBox = document.getElementById("warnings");
  warnBox.innerHTML = "";
  (data.warnings || []).forEach(w => {
    const div = document.createElement("div");
    div.className = "warning";
    div.textContent = w;
    warnBox.appendChild(div);
  });
  checkForUpdate();
  checkStorage();

  // Keep the currently-selected camera across a refresh (e.g. the poll that
  // fires when a nightly build finishes) instead of always snapping back to
  // cameras[0] — only fall back when the current selection no longer exists
  // (a genuinely new list, or the first load with none selected yet).
  state.cameras = data.cameras || [];
  if (!state.cameras.includes(state.camera)) state.camera = state.cameras[0] || null;
  mountCameraPicker();
  refresh();
}

function setActive(container, btn) {
  container.querySelectorAll(".pill").forEach(p => p.classList.remove("active"));
  btn.classList.add("active");
}

// --- Shared UI components ---

// A <select> of cameras, used identically by the navbar and (Feature C) the
// Config page's Cameras tab. opts.cameras accepts plain name strings (the
// navbar's case — GET /api/videos derives its list from videos on disk) or
// {value, label} objects (the Config page's case — index-based, fed from
// state.configData.cameras). The two lists are deliberately not unified: a
// newly added camera with no videos yet exists in one and not the other.
function cameraPicker(opts) {
  opts = opts || {};
  const select = document.createElement("select");
  if (opts.id) select.id = opts.id;
  if (opts.ariaLabel) select.setAttribute("aria-label", opts.ariaLabel);

  const entries = (opts.cameras || []).map(c =>
    (typeof c === "string") ? {value: c, label: c} : c);

  if (!entries.length) {
    const o = document.createElement("option");
    o.disabled = true;
    o.selected = true;
    o.textContent = opts.emptyLabel || "No cameras";
    select.appendChild(o);
    select.disabled = true;
  } else {
    entries.forEach(entry => {
      const o = document.createElement("option");
      o.value = entry.value;
      o.textContent = entry.label;
      if (String(entry.value) === String(opts.selected)) o.selected = true;
      select.appendChild(o);
    });
    // No option matched opts.selected: leave none marked `selected`, so the
    // browser's native default (first option) applies.
  }

  select.onchange = () => { if (opts.onSelect) opts.onSelect(select.value); };

  if (opts.disabled) {
    select.disabled = true;
    select.title = opts.disabledTitle || "";
  }

  return selectWrap(select, "cam-select" + (opts.rounded ? " is-rounded" : ""));
}

// (Re)builds the navbar's camera <select> from state.cameras/state.camera,
// then syncs the rest of the nav to match (view-select value, disabled
// state, active pills).
function mountCameraPicker() {
  const mount = document.getElementById("camera-picker");
  if (!mount) return;
  mount.innerHTML = "";
  mount.appendChild(cameraPicker({
    id: "camera-select",
    ariaLabel: "Camera",
    cameras: state.cameras,
    selected: state.camera,
    emptyLabel: "No cameras with videos yet",
    rounded: true,
    onSelect: value => { state.camera = value; refresh(); },
  }));
  syncNav();
}

// Keeps the header's controls consistent with state.type: the view <select>
// shows the last video view even while a camera-independent tab is open, the
// camera picker is disabled (but left visible, with an explanatory tooltip)
// on those tabs since they never read state.camera, and exactly one #types
// pill is active only when state.type is itself one of those tabs.
function syncNav() {
  const viewSelect = document.getElementById("view-select");
  if (viewSelect) viewSelect.value = state.lastVideoView;

  const camSelect = document.getElementById("camera-select");
  if (camSelect) {
    const independent = !VIDEO_VIEWS.includes(state.type);
    camSelect.disabled = independent || !state.cameras.length;
    camSelect.title = independent ? "This view isn't camera-specific" : "";
  }

  document.querySelectorAll("#types .pill").forEach(p => {
    p.classList.toggle("active", p.dataset.type === state.type);
  });
}

// Unsaved Config edits live only in state.configData. Anything that would
// replace that page (the nav, a re-fetch of the config) asks first.
function configDirty() {
  return state.type === "config" && M.isDirty(state.cfgSnapshot, state.configData);
}
function confirmDiscardConfig(what) {
  return !configDirty()
    || confirm(`You have unsaved Config changes. ${what} and discard them?`);
}

function refresh() {
  if (state.type !== "config") {
    document.getElementById("cfg-footer").classList.remove("visible");
    state.cfgSnapshot = null;   // no Config page, no unsaved edits to guard
  }
  // The sidebar only means something on the video views; elsewhere it was an
  // empty 260px column. (Config gets it back in the next phase.)
  document.getElementById("sidebar").hidden = !VIDEO_VIEWS.includes(state.type);
  if (state.type === "storage") renderStorage();
  else if (state.type === "cameras") renderAvailability();
  else if (state.type === "forecast") renderForecast();
  else if (state.type === "config") renderConfig();
  else renderList();
}

document.getElementById("view-select").addEventListener("change", e => {
  if (!confirmDiscardConfig("Leave Config")) { syncNav(); return; }
  state.type = e.target.value;
  state.lastVideoView = e.target.value;
  syncNav();
  refresh();
});

document.getElementById("types").addEventListener("click", e => {
  if (!e.target.dataset.type) return;
  if (!confirmDiscardConfig(e.target.dataset.type === "config" ? "Reload Config" : "Leave Config")) return;
  state.type = e.target.dataset.type;
  setActive(document.getElementById("types"), e.target);
  syncNav();
  refresh();
});

function goHome() {
  if (!confirmDiscardConfig("Leave Config")) return;
  state.type = "daily";
  state.lastVideoView = "daily";
  syncNav();
  refresh();
}
const homeLink = document.getElementById("home-link");
homeLink.addEventListener("click", goHome);
homeLink.addEventListener("keydown", e => {
  if (e.key === "Enter" || e.key === " ") { e.preventDefault(); goHome(); }
});
// The version link lives inside the clickable brand region — without this,
// opening the release notes would also fire goHome() via bubbling.
document.getElementById("version").addEventListener("click", e => e.stopPropagation());

const helpBtn = document.getElementById("help-btn");
const helpDropdown = document.getElementById("help-dropdown");
function closeHelpMenu() {
  helpDropdown.hidden = true;
  helpBtn.setAttribute("aria-expanded", "false");
}
helpBtn.addEventListener("click", e => {
  e.stopPropagation();
  if (!helpDropdown.hidden) { closeHelpMenu(); return; }
  helpDropdown.hidden = false;
  helpBtn.setAttribute("aria-expanded", "true");
});
document.addEventListener("click", e => {
  if (!helpDropdown.hidden && !e.target.closest(".help-menu")) closeHelpMenu();
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && !helpDropdown.hidden) closeHelpMenu();
});

// Banner dismissals are per browser. The key carries a signature -- the
// version, or the severity tier -- so a banner comes back when the situation
// actually changes instead of being silenced forever by one click.
function bannerDismissed(key) {
  try { return localStorage.getItem("reolapse.dismissed." + key) === "1"; }
  catch (e) { return false; }   // private mode / storage disabled
}
function dismissBanner(key) {
  try { localStorage.setItem("reolapse.dismissed." + key, "1"); } catch (e) {}
}
function makeDismissable(div, key) {
  div.classList.add("warning-dismissable");
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "warn-dismiss";
  btn.setAttribute("aria-label", "Dismiss");
  btn.textContent = "×";
  btn.addEventListener("click", () => { dismissBanner(key); div.remove(); });
  div.appendChild(btn);
}

// Free-space banner. Thresholds are on *free* space, and fall back to the
// runway forecast: this host broke at a reported 98% used, which sounds
// survivable but was 2 GB free against ~1.2 GB/day of growth -- about a day.
// A percentage on its own reads as calm right up until writes start failing.
async function checkStorage() {
  const warnBox = document.getElementById("warnings");
  warnBox.querySelectorAll(".storage-banner").forEach(el => el.remove());
  let data;
  try { data = await (await fetch("/api/storage")).json(); }
  catch (e) { return; }   // best-effort, same as the update check
  const s = (data && data.system) || {};
  if (s.disk_used_pct == null) return;

  const freePct = 100 - s.disk_used_pct;
  const freeGB = s.disk_free_gb;
  const runway = (s.forecast || {}).runway_days;

  let tier = null, msg = null, severity = "";
  if (freePct <= 0 || freeGB <= 0.5) {
    tier = "full";
    severity = "warning-critical";
    msg = `Storage is effectively full — ${freeGB} GB free. Captures and video builds will fail.`;
  } else if (freePct < 5) {
    tier = "5";
    severity = "warning-critical";
    msg = `Storage critically low — ${freeGB} GB free (${freePct}%).`;
  } else if (freePct < 10) {
    tier = "10";
    severity = "warning-severe";
    msg = `Storage low — ${freeGB} GB free (${freePct}%).`;
  } else if (runway != null && runway < 7) {
    tier = "runway";
    severity = "warning-severe";
    msg = `Storage runs out in about ${Math.max(1, Math.round(runway))} day(s) at the current growth rate.`;
  }
  if (!tier) return;

  // These figures are only rewritten by a completed build, so a run of failed
  // builds leaves them days old -- say so rather than quoting stale free space
  // as if it were current.
  let staleNote = "";
  const gen = data.generated_at ? Date.parse(data.generated_at.replace(" ", "T")) : NaN;
  if (!isNaN(gen) && Date.now() - gen > 36 * 3600 * 1000) {
    staleNote = ` These figures are from ${data.generated_at} — use Refresh now on the Storage tab.`;
  }

  const key = `storage:${tier}:${data.generated_at || ""}`;
  if (bannerDismissed(key)) return;
  const div = document.createElement("div");
  div.className = `warning storage-banner ${severity}`;
  const text = document.createElement("span");
  text.className = "warn-text";
  text.textContent = msg + staleNote;
  div.appendChild(text);
  makeDismissable(div, key);
  warnBox.appendChild(div);
}

function checkForUpdate() {
  fetch("/api/update-check").then(r => r.json()).then(u => {
    const warnBox = document.getElementById("warnings");
    const existing = warnBox.querySelector(".update-banner");
    if (existing) existing.remove();
    if (!u.update_available || !u.release_url) return;
    // Keyed on the version, so dismissing v1.2.0 stays dismissed but the next
    // release announces itself again.
    const key = `update:${u.latest_version}`;
    if (bannerDismissed(key)) return;
    const div = document.createElement("div");
    div.className = "warning update-banner";
    const text = document.createElement("span");
    text.className = "warn-text";
    text.append(`A new version (v${u.latest_version}) is available — `);
    const link = document.createElement("a");
    link.href = u.release_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = "see what's new";
    text.appendChild(link);
    text.append(".");
    div.appendChild(text);
    makeDismissable(div, key);
    warnBox.appendChild(div);
  }).catch(() => {});   // best-effort; a failed check just means no banner
}

const VIDEO_VIEWS = ["daily", "yearly", "events"];
const MONTH_NAMES = M.MONTH_NAMES;

function makeVidItem(v) {
  const parsed = v.type === "events" ? M.parseEventLabel(v.label) : null;
  const iconName = parsed ? M.tagIconName(parsed.tag) : null;
  const div = h("div", {class: "vid-item"},
    h("span", {class: "vid-label"}, iconName ? icon(iconName) : null, h("span", {text: v.label})),
    h("span", {class: "size", text: `${v.size_mb} MB`}));
  div.onclick = () => play(v, div);
  return div;
}

function renderList() {
  const list = state.videos.filter(v => v.camera === state.camera && v.type === state.type);
  const box = document.getElementById("sidebar");
  box.innerHTML = "";
  let firstEl = null;

  // Daily/event labels start with YYYY-MM-DD, so they group naturally by
  // year and month. Yearly labels are just a year - nothing to group.
  if (state.type === "yearly") {
    list.forEach(v => {
      const el = makeVidItem(v);
      firstEl = firstEl || el;
      box.appendChild(el);
    });
  } else {
    const now = new Date();
    const curYear = String(now.getFullYear());
    const curMonth = String(now.getMonth() + 1).padStart(2, "0");
    const summary = (label, count) => h("summary", null,
      h("span", {class: "group-label", text: label}),
      h("span", {class: "group-count", text: String(count)}));

    M.groupByYearMonth(list).forEach(group => {
      const yearEl = h("details", {class: "year-group"}, summary(group.year, group.count));
      yearEl.open = group.year === curYear;
      group.months.forEach(mo => {
        const monthEl = h("details", {class: "month-group"}, summary(mo.name, mo.videos.length));
        monthEl.open = group.year === curYear && mo.month === curMonth;
        mo.videos.forEach(v => {
          const el = makeVidItem(v);
          firstEl = firstEl || el;
          monthEl.appendChild(el);
        });
        yearEl.appendChild(monthEl);
      });
      box.appendChild(yearEl);
    });
  }

  if (list.length) {
    play(list[0], firstEl);
  } else {
    const area = document.getElementById("player-area");
    area.innerHTML = "";
    area.appendChild(h("div", {id: "empty"},
      `No ${state.type} videos yet${state.camera ? " for " + state.camera : ""}.`,
      h("br"), "Run ", h("code", {text: "build_timelapse.py"}), " to create some."));
    state.current = null;
  }
}

function play(v, itemEl) {
  state.current = v;
  document.querySelectorAll(".vid-item").forEach(el => el.classList.remove("active"));
  if (itemEl) itemEl.classList.add("active");
  const area = document.getElementById("player-area");

  const video = h("video", {controls: true, autoplay: true, muted: true});
  video.muted = true;   // the attribute alone doesn't always satisfy autoplay policy
  video.src = v.url;
  const speedBtns = [0.5, 1, 2, 4].map(s => {
    const b = h("button", {class: "button is-small speed" + (s === 1 ? " active" : ""), text: `${s}\u00d7`});
    b.dataset.speed = String(s);
    return b;
  });
  const dl = h("a", {class: "dl", download: true, text: "download"});
  dl.href = v.url;
  // Daily videos carry their date as the label and yearly videos their year,
  // which is exactly what each build takes. Event videos are built per tag
  // span, so they get no button rather than a misleading one.
  const rebuildTitle = {daily: "Re-encode this day from the frames still on disk",
                        yearly: "Re-encode this year from its archived frames"}[v.type];
  const rebuildBtn = rebuildTitle
    ? h("button", {class: "button is-small is-ghost rebuild", title: rebuildTitle, text: "rebuild"}) : null;
  const delBtn = h("button", {class: "button is-small is-ghost del",
                              title: "Delete this video from disk", text: "delete"});

  const controls = h("div", {id: "controls"},
    h("span", {class: "ctl-label", text: `${v.camera} \u00b7 ${v.label}`}),
    h("span", {class: "ctl-label", text: "Speed:"}),
    speedBtns, dl, rebuildBtn, delBtn);
  area.innerHTML = "";
  area.appendChild(h("div", {class: "video-wrap"}, video, controls));

  speedBtns.forEach(b => {
    b.onclick = () => {
      video.playbackRate = parseFloat(b.dataset.speed);
      speedBtns.forEach(x => x.classList.remove("active"));
      b.classList.add("active");
    };
  });
  if (rebuildBtn) {
    rebuildBtn.onclick = () => {
      const source = v.type === "yearly" ? "its archived frames" : "the frames still on disk";
      if (!confirm(`Rebuild ${v.camera} ${v.label} from ${source}? `
                   + `The existing video is only replaced once the new encode is verified.`)) return;
      startBuild(v.label, v.camera, rebuildBtn, v.type);
    };
  }

  delBtn.onclick = async () => {
    if (!confirm(`Delete ${v.camera} ${v.label} (${v.size_mb} MB) from disk?\n\n`
                 + deleteHint(v))) return;
    const url = `/api/videos/${encodeURIComponent(v.camera)}/${v.type}`
              + `/${encodeURIComponent(v.label)}.mp4`;
    let res, data;
    try {
      res = await fetch(url, {method: "DELETE"});
      data = await res.json();
    } catch (e) { alert("Delete failed: " + e); return; }
    if (res.status === 401) {
      alert("Deleting a video needs the Config-page passcode — open the Config tab and sign in first.");
      return;
    }
    if (data.error) { alert("Delete failed: " + data.error); return; }
    if (data.warning) alert(data.warning);
    state.videos = state.videos.filter(
      x => !(x.camera === v.camera && x.type === v.type && x.label === v.label));
    renderList();
  };
}

// What deleting each video type actually costs. The rules differ: yearly
// videos are always rebuildable (their frame archive is never pruned), daily
// and event videos only while their source snapshots survive
// storage.keep_snapshots_days.
function deleteHint(v) {
  if (v.type === "yearly") {
    return `You can rebuild it any time: build_timelapse.py yearly --year ${v.label} --force`;
  }
  const date = (v.label.match(/^\d{4}-\d{2}-\d{2}/) || [])[0];
  const cmd = v.type === "events"
    ? `build_timelapse.py events --date ${date} --camera ${v.camera}`
    : `build_timelapse.py daily --date ${date} --camera ${v.camera}`;
  return `Rebuildable with \`${cmd}\` only while that day's snapshot frames still exist. `
       + `Otherwise this is permanent.`;
}

function fmtGB(n) {
  return n >= 1 ? n.toFixed(2) + " GB" : Math.round(n * 1024) + " MB";
}

// --- Forecast tab ----------------------------------------------------------
const DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

const FC_LABELS = {
  storm: "Thunderstorms", wind: "Windy", snow: "Snow",
  "full-moon": "Full moon", "blue-moon": "Blue moon",
  "harvest-moon": "Harvest moon", "blood-moon": "Blood moon",
  "lunar-eclipse": "Lunar eclipse",
};

// How each `agreement` value reads in plain English. These describe what the
// sources actually said — we deliberately don't collapse them into an invented
// "confidence: 73%" score, because that number would be ours, not the
// forecast's. Lead time is shown separately and speaks for itself.
const FC_AGREEMENT = {
  both: "Both forecasts agree",
  "open-meteo-only": "Open-Meteo only — the NWS forecast doesn't show it",
  "nws-only": "NWS only — Open-Meteo doesn't show it",
  "single-source": "One forecast only — beyond the NWS 7-day range",
};

function fcIsMoon(kind) { return kind !== "storm" && kind !== "snow" && kind !== "wind"; }

function fcChip(ev) {
  const kindClass = ["storm", "wind", "snow"].includes(ev.kind) ? ev.kind : "moon";
  const span = document.createElement("span");
  span.className = `fc-chip fc-chip-${kindClass}`;
  const iconName = M.tagIconName(ev.kind);
  if (iconName) span.appendChild(icon(iconName));
  const label = FC_LABELS[ev.kind] || ev.kind;
  // Moon events carry no percentage on purpose — they're computed, not
  // predicted, so a probability would be a lie.
  span.append(label);
  if (ev.probability != null && !ev.certain) {
    span.append(" ", h("span", {class: "pct", text: `${ev.probability}%`}));
  }
  return span;
}

function fcDayLabel(iso, leadDays) {
  // Parse as a plain local date — new Date("2026-08-09") would be parsed as
  // UTC midnight and can render as the previous day west of Greenwich.
  const [y, m, d] = iso.split("-").map(Number);
  const date = new Date(y, m - 1, d);
  const when = leadDays === 0 ? "today" : leadDays === 1 ? "tomorrow" : `in ${leadDays} days`;
  return {
    dow: DAY_NAMES[date.getDay()],
    rest: ` ${MONTH_NAMES[m - 1]} ${d}`,
    when,
  };
}

function fcDateEl(label) {
  return h("span", {class: "fc-date"}, h("b", {text: label.dow}), label.rest);
}

let fcRecordingSeq = 0;

// The "Records" chip: a real button that toggles an explainer (hover and
// keyboard focus show it too, via CSS). Null unless the decision says the
// event would trigger a recording.
function fcRecordsChip(ev, recording) {
  if (!recording) return null;
  const verdict = M.wouldRecord(recording, ev, recording.cameras || []);
  if (!verdict.records) return null;
  const tipId = `fc-rec-tip-${++fcRecordingSeq}`;
  const tip = h("span", {class: "fc-rec-tip", id: tipId, role: "note", text: verdict.reason});
  const btn = h("button", {type: "button", class: "fc-rec-btn", "aria-expanded": "false",
                           "aria-controls": tipId}, icon("camera"), "Records");
  const wrap = h("span", {class: "fc-rec"}, btn, tip);
  btn.addEventListener("click", () => {
    const open = wrap.classList.toggle("open");
    btn.setAttribute("aria-expanded", open ? "true" : "false");
  });
  return wrap;
}

function fcEventDetail(ev, recording) {
  const wrap = document.createElement("div");
  wrap.className = "fc-event";

  const head = document.createElement("div");
  head.className = "fc-event-head";
  const headIcon = M.tagIconName(ev.kind);
  if (headIcon) head.appendChild(icon(headIcon));
  head.appendChild(h("span", {text: ev.headline || FC_LABELS[ev.kind] || ev.kind}));
  const records = fcRecordsChip(ev, recording);
  if (records) head.appendChild(records);
  wrap.appendChild(head);

  if (ev.certain) {
    const line = document.createElement("div");
    line.className = "fc-certain";
    line.textContent = "Certain — calculated from orbital mechanics, not forecast";
    wrap.appendChild(line);
    return wrap;
  }

  if (ev.window) {
    const line = document.createElement("div");
    line.className = "fc-event-line";
    line.textContent = `Expected around ${ev.window}`;
    wrap.appendChild(line);
  }
  if (ev.detail) {
    const line = document.createElement("div");
    line.className = "fc-event-line";
    line.textContent = ev.detail;
    wrap.appendChild(line);
  }
  if (ev.peak_cape || (ev.kind === "storm" && ev.peak_gust)) {
    // A storm quotes gusts only when they also cleared the wind threshold.
    const line = document.createElement("div");
    line.className = "fc-event-line";
    const parts = [];
    if (ev.peak_cape) parts.push(`Peak instability ${ev.peak_cape} J/kg`);
    if (ev.peak_gust) parts.push(`peak gusts ${ev.peak_gust} km/h`);
    line.textContent = parts.join(" · ").replace(/^p/, "P");
    wrap.appendChild(line);
  }
  if (ev.probability != null) {
    const meter = document.createElement("div");
    meter.className = "fc-meter";
    const fill = document.createElement("span");
    fill.style.width = `${Math.max(2, Math.min(100, ev.probability))}%`;   // CSSOM, allowed by the CSP
    meter.appendChild(fill);
    wrap.appendChild(meter);
    const line = document.createElement("div");
    line.className = "fc-event-line";
    // The APIs' number is the chance of precipitation; a storm's says "rain"
    // so it never reads as "60% chance of a storm".
    line.textContent = `${ev.probability}% chance of ${ev.probability_of || "precipitation"}`;
    wrap.appendChild(line);
  }
  const agree = document.createElement("div");
  agree.className = "fc-agree";
  agree.textContent = FC_AGREEMENT[ev.agreement] || "";
  wrap.appendChild(agree);
  return wrap;
}

async function renderForecast() {
  document.getElementById("sidebar").innerHTML = "";
  const area = document.getElementById("player-area");
  area.innerHTML = `<div id="empty">Loading forecast&hellip;</div>`;

  let data;
  try {
    const res = await fetch("/api/forecast");
    data = await res.json();
    if (data.error) throw new Error(data.error);
  } catch (err) {
    area.innerHTML = "";
    area.appendChild(h("div", {id: "empty"}, "Forecast unavailable.", h("br"), err.message));
    return;
  }

  const view = document.createElement("div");
  view.id = "forecast-view";

  const nDays = (data.days || []).length;
  const generated = data.generated_at
    ? new Date(data.generated_at).toLocaleString([], {month: "short", day: "numeric",
                                                     hour: "numeric", minute: "2-digit"})
    : "unknown";
  const head = document.createElement("div");
  head.className = "fc-head";
  head.append(h("div", {class: "fc-title", text: `Next ${nDays} days`}),
              h("div", {class: "fc-sub", text: `${data.timezone || "local time"} \u00b7 updated ${generated}`}));
  view.appendChild(head);

  if (data.stale) {
    const note = document.createElement("div");
    note.className = "fc-note";
    note.textContent = `The weather services aren't responding right now, so this is the `
      + `last forecast that came through — about ${data.stale_minutes} minutes old.`;
    view.appendChild(note);
  }
  (data.warnings || []).forEach(w => {
    const note = document.createElement("div");
    note.className = "fc-note";
    note.textContent = w;
    view.appendChild(note);
  });

  const list = document.createElement("div");
  list.className = "fc-days";
  (data.days || []).forEach(day => {
    const label = fcDayLabel(day.date, day.lead_days);
    const when = label.when;
    const leadClass = day.lead_days <= 2 ? "lead-near" : day.lead_days <= 6 ? "lead-mid" : "lead-far";

    if (!day.events.length) {
      const row = document.createElement("div");
      row.className = "fc-day quiet";
      row.append(fcDateEl(label), h("span", {class: "fc-when", text: when}),
                 h("span", {class: "fc-nothing", text: "nothing expected"}));
      list.appendChild(row);
      return;
    }

    const det = document.createElement("details");
    det.className = `fc-day ${leadClass}`;
    // Near-term days with something happening open by default — that's the
    // part you'd actually act on.
    det.open = day.lead_days <= 2;
    const summary = document.createElement("summary");
    summary.append(fcDateEl(label), h("span", {class: "fc-when", text: when}));
    const chips = document.createElement("span");
    chips.className = "fc-chips";
    day.events.forEach(ev => chips.appendChild(fcChip(ev)));
    summary.appendChild(chips);
    det.appendChild(summary);

    const body = document.createElement("div");
    body.className = "fc-body";
    day.events.forEach(ev => body.appendChild(fcEventDetail(ev, data.recording)));
    if (!day.nws_covered && day.events.some(e => !fcIsMoon(e.kind))) {
      const line = document.createElement("div");
      line.className = "fc-agree";
      line.textContent = "This far out only one forecast model reaches, so treat it as a heads-up "
        + "rather than a plan — it should firm up over the next few days.";
      body.appendChild(line);
    }
    det.appendChild(body);
    list.appendChild(det);
  });
  view.appendChild(list);

  if (data.next_full_moon) {
    const foot = document.createElement("div");
    foot.className = "fc-footnote";
    const [y, m, d] = data.next_full_moon.date.split("-").map(Number);
    foot.textContent = `Next full moon after this window: ${MONTH_NAMES[m - 1]} ${d}, `
      + `${data.next_full_moon.days_away} days past the last day shown.`;
    view.appendChild(foot);
  }

  area.innerHTML = "";
  area.appendChild(view);
}

async function renderStorage() {
  document.getElementById("sidebar").innerHTML = "";
  const area = document.getElementById("player-area");
  area.innerHTML = `<div id="empty">Loading storage stats&hellip;</div>`;

  const res = await fetch("/api/storage");
  const data = await res.json();
  if (!data.generated_at) {
    area.innerHTML = "";
    area.appendChild(h("div", {id: "empty"}, "No storage stats yet.", h("br"),
      "They're generated after the first nightly build (or run ",
      h("code", {text: "storage_stats.py"}), " manually)."));
    return;
  }

  const s = data.system;
  const r = s.retention || {};
  const f = s.forecast || {};
  const b = s.build_time || {};
  const forever = days => !days;

  const cards = [
    ["Disk used", `${s.disk_used_pct}%`, `${s.disk_free_gb} GB free of ${s.disk_total_gb} GB`],
    ["Snapshots (rolling)", fmtGB(s.snapshots_gb), `+${fmtGB(s.snapshots_gb_per_day)}/day`],
    [`Daily videos (${forever(r.daily_video_days) ? "kept forever" : r.daily_video_days + "d retention"})`,
     fmtGB(s.daily_video_gb_total), `+${fmtGB(s.daily_video_gb_per_day)}/day`],
    ["Yearly archive frames (always kept forever)", fmtGB(s.yearly_frames_gb), `+${fmtGB(s.yearly_gb_per_day)}/day`],
    ["Avg build time", b.avg_minutes != null ? `${b.avg_minutes} min` : "\u2014",
     b.samples ? `last: ${(b.last_seconds / 60).toFixed(1)} min \u00b7 ${b.samples} build(s) tracked` : "no builds recorded yet"],
  ];

  const verdictText = {
    shortage: `Storage shortage: ${fmtGB(f.shortage_gb)} short`,
    excess: `Storage headroom: ${fmtGB(f.excess_gb)} to spare`,
    runway: `Storage runway: ${f.runway_label}`,
  }[f.verdict] || "Storage forecast unavailable";
  const boundedNote = f.growth_needed_gb > 0
    ? `Tiers with retention set still need ${fmtGB(f.growth_needed_gb)} more before reaching their ${fmtGB(f.bounded_ceiling_gb)} ceiling.`
    : `Tiers with retention set are already at their steady-state size (${fmtGB(f.bounded_ceiling_gb)}).`;
  const unboundedNote = f.unbounded_gb_per_day > 0
    ? `Everything without a retention limit \u2014 always including the yearly archive frames, by design \u2014 grows at ${fmtGB(f.unbounded_gb_per_day)}/day (${fmtGB(f.unbounded_gb_per_year)}/year).`
    : `Every other tier has a retention limit, so total usage stops growing once each reaches it.`;

  const retentionLine = `Retention: snapshots ${forever(r.snapshot_days) ? "forever" : r.snapshot_days + " days"}`
    + ` \u00b7 daily video ${forever(r.daily_video_days) ? "forever" : r.daily_video_days + " days"}`
    + ` \u00b7 yearly video ${forever(r.yearly_video_years) ? "forever" : r.yearly_video_years + " years"}`
    + ` \u00b7 events ${forever(r.events_video_days) ? "forever" : r.events_video_days + " days"}`;

  const camRows = Object.entries(data.cameras).map(([name, c]) => h("tr", null,
    h("td", {text: name}),
    h("td", {text: `${c.avg_snapshot_kb} KB`}),
    h("td", {text: `${fmtGB(c.snapshots_gb_per_day)}/day`}),
    h("td", {text: `${c.daily_video_avg_mb} MB/day`}),
    h("td", {text: `${fmtGB(c.yearly_gb_per_day)}/day`}),
    h("td", {text: c.events_count ? fmtGB(c.events_gb_total) : "\u2014"})));

  const refreshBtn = h("button", {type: "button", id: "storage-refresh",
                                  class: "button is-small storage-refresh", text: "Refresh now"});
  const view = h("div", {id: "storage-view"},
    h("div", {class: "stat-cards"}, cards.map(([label, val, sub]) =>
      h("div", {class: "stat-card"},
        h("div", {class: "stat-label", text: label}),
        h("div", {class: "stat-value", text: val}),
        h("div", {class: "stat-sub", text: sub})))),
    h("div", {class: "retention-line", text: retentionLine}),
    h("div", {class: `forecast-banner forecast-${["shortage", "excess", "runway"].includes(f.verdict) ? f.verdict : "runway"}`},
      h("div", {class: "forecast-title", text: verdictText}),
      h("div", {class: "forecast-detail", text: `${boundedNote} ${unboundedNote}`})),
    h("table", {class: "stat-table"},
      h("thead", null, h("tr", null, ["Camera", "Avg frame", "Snapshots", "Daily video", "Yearly archive", "Events"]
        .map(t => h("th", {text: t})))),
      h("tbody", null, camRows)),
    h("div", {class: "stat-footnote"},
      `Updated ${data.generated_at} \u00b7 refreshed after each nightly build `, refreshBtn));
  area.innerHTML = "";
  area.appendChild(view);

  // Recompute on demand. Without this the only way to update these figures is
  // to complete a daily build, so a stretch of failed builds -- or a disk that
  // was just expanded -- leaves the page quoting numbers that are days old.
  refreshBtn.addEventListener("click", async () => {
    refreshBtn.disabled = true;
    refreshBtn.textContent = "Refreshing\u2026";
    try {
      const r = await fetch("/api/storage/refresh", {method: "POST"});
      if (!r.ok) throw new Error("refresh failed");
      await renderStorage();    // redraw with the new figures
      checkStorage();           // thresholds may have crossed either way
    } catch (e) {
      refreshBtn.disabled = false;
      refreshBtn.textContent = "Refresh failed \u2014 try again";
    }
  });
}

// ---------------------------------------------------------------------
// Cameras / availability
// ---------------------------------------------------------------------
const REASON_LABELS = {
  unreachable: "camera unreachable",
  timeout: "timed out",
  bad_response: "bad response (not a JPEG)",
  http_error: "HTTP error",
  write_failed: "disk write failed",
  error: "other error",
};

function fmtClock(sec) {
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return String(h).padStart(2, "0") + ":" + String(m).padStart(2, "0");
}

function fmtDuration(sec) {
  if (sec < 90) return Math.round(sec) + "s";
  if (sec < 5400) return Math.round(sec / 60) + " min";
  return (sec / 3600).toFixed(1) + " h";
}

// Shared by the Cameras view and the Rebuild button in the player.
// `label` is the date for a daily build, the year for a yearly one.
async function startBuild(label, camera, btn, kind = "daily") {
  const original = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "Starting…"; }
  const body = kind === "yearly"
    ? {kind: "yearly", year: Number(label), camera: camera || null}
    : {kind: "daily", date: label, camera: camera || null};
  let res, data;
  try {
    res = await fetch("/api/build", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    data = await res.json().catch(() => ({}));
  } catch (e) {
    if (btn) { btn.disabled = false; btn.textContent = original; }
    alert("Could not start the build: " + e);
    return false;
  }
  if (btn) { btn.disabled = false; btn.textContent = original; }
  if (res.status === 401) {
    alert("Starting a build needs the Config-page passcode — open the Config tab and sign in first.");
    return false;
  }
  if (res.status === 409) {
    alert("A build is already running. Only one runs at a time — wait for the header indicator to clear, then try again.");
    return false;
  }
  if (!res.ok || data.error) {
    alert("Could not start the build: " + (data.error || res.status));
    return false;
  }
  pollBuildStatus();   // surface it in the header without waiting for the next tick
  return true;
}

function availCameraRow(c) {
  const row = document.createElement("div");
  row.className = "avail-row";

  const line = document.createElement("div");
  line.className = "avail-line";
  const name = document.createElement("span");
  name.className = "avail-name";
  name.textContent = c.camera;
  line.appendChild(name);

  const bar = document.createElement("div");
  bar.className = "avail-bar";
  const fill = document.createElement("div");
  const pct = c.availability_pct;
  fill.className = "avail-fill" + (pct === null ? "" : pct < 80 ? " bad" : pct < 98 ? " warn" : "");
  fill.style.width = (pct === null ? 0 : pct) + "%";
  bar.appendChild(fill);
  line.appendChild(bar);

  const pctEl = document.createElement("span");
  pctEl.className = "avail-pct";
  pctEl.textContent = pct === null ? "—" : pct + "%";
  line.appendChild(pctEl);
  row.appendChild(line);

  const bits = [];
  if (c.captured === null) {
    bits.push("no frames and no video — nothing left to measure");
  } else {
    bits.push(c.captured + " of " + c.expected + " frames");
    if (c.missed) bits.push(c.missed + " missed");
    if (c.longest_gap_seconds) bits.push("longest gap " + fmtDuration(c.longest_gap_seconds));
    if (c.gaps && c.gaps.length) {
      const shown = c.gaps.slice(0, 3).map(g => fmtClock(g.start) + "–" + fmtClock(g.end)).join(", ");
      const more = c.gaps.length > 3 ? " +" + (c.gaps.length - 3) + " more" : "";
      bits.push("gaps " + shown + more);
    }
  }
  Object.keys(c.reasons || {}).forEach(reason => {
    bits.push((REASON_LABELS[reason] || reason) + " ×" + c.reasons[reason]);
  });
  const detail = document.createElement("div");
  detail.className = "avail-detail";
  detail.textContent = bits.join(" · ");
  row.appendChild(detail);

  if (c.source === "video") {
    const note = document.createElement("div");
    note.className = "avail-detail avail-approx";
    note.textContent = "frames already pruned — counted from the built video, which undercounts event-burst frames";
    row.appendChild(note);
  }

  if (c.hourly_missed && c.hourly_missed.some(n => n > 0)) {
    const peak = Math.max.apply(null, c.hourly_missed);
    const strip = document.createElement("div");
    strip.className = "avail-hours";
    c.hourly_missed.forEach((n, hour) => {
      const cell = document.createElement("div");
      cell.className = "avail-hour";
      if (n > 0) {
        cell.classList.add("missed");
        cell.style.opacity = String(0.35 + 0.65 * (n / peak));
      }
      cell.title = String(hour).padStart(2, "0") + ":00 — " + n + " missed";
      strip.appendChild(cell);
    });
    row.appendChild(strip);
  }
  return row;
}

async function renderAvailability() {
  document.getElementById("sidebar").innerHTML = "";
  const area = document.getElementById("player-area");
  area.innerHTML = `<div id="empty">Loading camera availability&hellip;</div>`;

  let data;
  try {
    data = await (await fetch("/api/availability?days=14")).json();
  } catch (e) {
    area.innerHTML = `<div id="empty">Could not load availability.</div>`;
    return;
  }

  area.innerHTML = `<div id="cameras-view"></div>`;
  const view = area.querySelector("#cameras-view");

  const box = document.createElement("div");
  box.className = "build-box";
  const title = document.createElement("div");
  title.className = "forecast-title";
  title.textContent = "Build videos for a date";
  const blurb = document.createElement("div");
  blurb.className = "forecast-detail";
  blurb.textContent = "Rebuilds the timelapse for a day from the frames still on disk. Only possible while "
    + "those frames survive the snapshot retention window — past that, the day is gone. "
    + "One build runs at a time.";
  box.append(title, blurb);

  const row = document.createElement("div");
  row.className = "build-row";
  const dateInput = document.createElement("input");
  dateInput.className = "input is-small";
  dateInput.type = "date";
  dateInput.value = new Date(Date.now() - 86400000).toISOString().slice(0, 10);
  dateInput.max = new Date().toISOString().slice(0, 10);
  const camSel = document.createElement("select");
  camSel.setAttribute("aria-label", "Camera to build");
  const anyOpt = document.createElement("option");
  anyOpt.value = "";
  anyOpt.textContent = "All cameras";
  camSel.appendChild(anyOpt);
  state.cameras.forEach(cam => {
    const opt = document.createElement("option");
    opt.value = cam;
    opt.textContent = cam;
    camSel.appendChild(opt);
  });
  const go = document.createElement("button");
  go.className = "button is-small storage-refresh";
  go.textContent = "Build";
  go.onclick = async () => {
    if (!dateInput.value) { alert("Pick a date first."); return; }
    if (await startBuild(dateInput.value, camSel.value, go)) {
      go.textContent = "Started";
      setTimeout(() => { go.textContent = "Build"; }, 2500);
    }
  };
  row.append(dateInput, selectWrap(camSel), go);
  box.appendChild(row);
  view.appendChild(box);

  (data.days || []).forEach(day => {
    const card = document.createElement("div");
    card.className = "avail-day";
    const head = document.createElement("div");
    head.className = "avail-head";
    const d = document.createElement("span");
    d.className = "avail-date";
    d.textContent = day.date;
    head.appendChild(d);
    const rebuild = document.createElement("button");
    rebuild.className = "button is-small storage-refresh";
    rebuild.textContent = "Build this day";
    rebuild.onclick = () => startBuild(day.date, "", rebuild);
    head.appendChild(rebuild);
    card.appendChild(head);
    (day.cameras || []).forEach(c => card.appendChild(availCameraRow(c)));
    view.appendChild(card);
  });

  const note = document.createElement("div");
  note.className = "stat-footnote";
  note.textContent = "Measured against the schedule for each camera (its own interval and capture window), "
    + "reconstructed from the frames on disk. Storm bursts add frames, so a stormy day can read 100%. "
    + "Updated " + (data.generated_at || "");
  view.appendChild(note);
}

// ---------------------------------------------------------------------
// Config page
// ---------------------------------------------------------------------
const EVENT_TAGS = ["storm", "wind", "snow", "rain", "full-moon", "blue-moon",
                    "harvest-moon", "blood-moon", "lunar-eclipse"];

// Slider presets (STORM_/SNOW_SENSITIVITY_PRESETS, VIDEO_QUALITY_PRESETS) live
// in model.js with the matching logic; see sensitivityGroup() below.
const {STORM_SENSITIVITY_PRESETS, WIND_SENSITIVITY_PRESETS, SNOW_SENSITIVITY_PRESETS,
       VIDEO_QUALITY_PRESETS} = M;

async function renderConfig() {
  state.cfgSnapshot = null;   // set again once the form has rendered
  document.getElementById("sidebar").innerHTML = "";
  const area = document.getElementById("player-area");
  area.innerHTML = `<div id="empty">Loading configuration&hellip;</div>`;
  document.getElementById("cfg-footer").classList.remove("visible");

  // Is a passcode gate in front of the Config API? (Opt-in; if no passcode is
  // set the whole app stays open and this just reports enabled:false.)
  let auth = {enabled: false, authed: true};
  try { auth = await (await fetch("/api/auth")).json(); } catch (e) {}
  state.authEnabled = !!auth.enabled;
  state.authed = !!auth.authed;
  if (state.authEnabled && !state.authed) { renderLogin(area); return; }

  const res = await fetch("/api/config");
  if (res.status === 401) {   // session expired between the two calls
    state.authed = false;
    renderLogin(area);
    return;
  }
  const data = await res.json();
  if (data.error) {
    area.innerHTML = "";
    area.appendChild(h("div", {id: "empty", text: data.error}));
    return;
  }
  state.configData = M.migrateConfig(data.config);
  state.accentColors = data.accent_colors || Object.keys(M.ACCENT_HEX);
  state.passwordVars = data.password_vars || [];
  state.mqttPasswordVars = data.mqtt_password_vars || [];
  state.detectedTimezone = data.detected_timezone || null;
  state.webappLimits = data.webapp_limits || {};
  renderConfigForm(area);
}

// Passcode gate shown when the Config API is locked. Keeps the save/restart
// footer hidden — nothing to save until you're in.
function renderLogin(area) {
  document.getElementById("cfg-footer").classList.remove("visible");
  const wrap = document.createElement("div");
  wrap.id = "cfg-view";
  const card = document.createElement("div");
  card.className = "cfg-section cfg-login";
  card.innerHTML = `<h3>Config page locked</h3>
    <div class="cfg-hint-block">This page can edit <code>config.yaml</code> and
    scan your network, so it's protected by a passcode. Video browsing stays
    open — only the Config tab is gated.</div>`;

  const row = document.createElement("div");
  row.className = "cfg-login-row";
  const input = document.createElement("input");
  input.className = "input is-small";
  input.type = "password";
  input.placeholder = "Passcode";
  input.autofocus = true;
  const btn = document.createElement("button");
  btn.className = "button is-small is-primary";
  btn.textContent = "Unlock";
  const msg = document.createElement("div");
  msg.className = "cfg-msg";

  const submit = async () => {
    msg.className = "cfg-msg";
    msg.textContent = "Checking…";
    btn.disabled = true;
    try {
      const res = await fetch("/api/auth", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({passcode: input.value}),
      });
      const data = await res.json();
      if (res.ok) { renderConfig(); return; }
      msg.className = "cfg-msg error";
      msg.textContent = data.error || "Incorrect passcode.";
    } catch (e) {
      msg.className = "cfg-msg error";
      msg.textContent = "Login failed: " + e;
    }
    btn.disabled = false;
    input.select();
  };
  btn.onclick = submit;
  input.addEventListener("keydown", e => { if (e.key === "Enter") submit(); });

  row.appendChild(input);
  row.appendChild(btn);
  card.appendChild(row);
  card.appendChild(msg);
  wrap.appendChild(card);
  area.innerHTML = "";
  area.appendChild(wrap);
  input.focus();
}

// Thin wrappers: the logic is in model.js, the object they edit is
// state.configData (edited in place, so unknown keys survive a save).
function cfgGet(path, dflt) { return M.cfgGet(state.configData, path, dflt); }
function cfgSet(path, value) { M.cfgSet(state.configData, path, value); }
function cfgDelete(path) { M.cfgDelete(state.configData, path); }

function fieldRow(labelText, hintText, inputEl, colLayout) {
  const row = document.createElement("div");
  row.className = "cfg-row" + (colLayout ? " cfg-row-col" : "");
  const label = document.createElement("div");
  label.className = "cfg-label";
  label.append(labelText);
  if (hintText) label.append(richText(h("span", {class: "cfg-hint"}), hintText));
  row.appendChild(label);
  row.appendChild(inputEl);
  return row;
}

function textField(path, opts) {
  opts = opts || {};
  const input = document.createElement("input");
  input.className = "input is-small";
  input.type = "text";
  input.value = cfgGet(path, opts.default != null ? opts.default : "");
  if (opts.readonly) input.readOnly = true;
  if (opts.placeholder) input.placeholder = opts.placeholder;
  input.oninput = () => cfgSet(path, input.value);
  return input;
}

function numberField(path, opts) {
  opts = opts || {};
  const input = document.createElement("input");
  input.className = "input is-small";
  input.type = "number";
  if (opts.step) input.step = opts.step;
  if (opts.min != null) input.min = opts.min;
  if (opts.max != null) input.max = opts.max;
  input.value = cfgGet(path, opts.default != null ? opts.default : 0);
  input.oninput = () => cfgSet(path, input.value === "" ? null : parseFloat(input.value));
  return input;
}

// Whole-number setting whose range comes from the server (webapp_limits).
// Empty removes the key so the setting falls back to its default; anything
// else is sent as typed (no rounding or clamping) and the server rejects a
// bad value with its own message.
function intField(path, limits) {
  limits = limits || {};
  const input = document.createElement("input");
  input.className = "input is-small";
  input.type = "number";
  input.step = 1;
  if (limits.min != null) input.min = limits.min;
  if (limits.max != null) input.max = limits.max;
  input.value = cfgGet(path, limits.default != null ? limits.default : "");
  input.oninput = () => {
    if (input.value === "") cfgDelete(path);
    else cfgSet(path, Number(input.value));
  };
  return input;
}

function selectField(path, options, opts) {
  opts = opts || {};
  const select = document.createElement("select");
  const current = cfgGet(path, opts.default);
  options.forEach(value => {
    const o = document.createElement("option");
    o.value = value;
    o.textContent = value;
    if (value === current) o.selected = true;
    select.appendChild(o);
  });
  select.onchange = () => cfgSet(path, select.value);
  return selectWrap(select);
}

const X264_PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast",
                      "medium", "slow", "slower", "veryslow"];

function checkboxField(path, opts) {
  opts = opts || {};
  const input = document.createElement("input");
  input.type = "checkbox";
  input.checked = !!cfgGet(path, !!opts.default);
  input.onchange = () => cfgSet(path, input.checked);
  // Bulma styles a checkbox through its label; the label also widens the click target.
  return h("label", {class: "checkbox"}, input);
}

function tzOptions() {
  try { if (Intl.supportedValuesOf) return Intl.supportedValuesOf("timeZone"); } catch (e) {}
  return ["UTC", "America/New_York", "America/Chicago", "America/Denver",
          "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu",
          "America/Toronto", "America/Sao_Paulo", "Europe/London", "Europe/Paris",
          "Europe/Berlin", "Europe/Moscow", "Asia/Kolkata", "Asia/Shanghai",
          "Asia/Tokyo", "Australia/Sydney"];
}

// Auto by default (a disabled field showing the detected zone); tick to set a
// zone manually from a dropdown. Writes capture.timezone: "" = auto.
function timezoneField() {
  const wrap = document.createElement("div");
  wrap.className = "tz-field";
  const detected = state.detectedTimezone;

  const toggle = document.createElement("label");
  toggle.className = "checkbox tz-manual-toggle";
  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.checked = !!cfgGet("capture.timezone", "");
  toggle.appendChild(cb);
  toggle.appendChild(document.createTextNode(" Set manually"));

  const control = document.createElement("div");
  control.className = "tz-control";

  function render() {
    control.innerHTML = "";
    if (cb.checked) {
      const preselect = cfgGet("capture.timezone", "") || detected || "UTC";
      const zones = tzOptions().slice();
      if (!zones.includes(preselect)) zones.unshift(preselect);
      const sel = document.createElement("select");
      sel.setAttribute("aria-label", "Time zone");
      zones.forEach(z => {
        const o = document.createElement("option");
        o.value = z; o.textContent = z;
        if (z === preselect) o.selected = true;
        sel.appendChild(o);
      });
      sel.onchange = () => cfgSet("capture.timezone", sel.value);
      cfgSet("capture.timezone", preselect);
      control.appendChild(selectWrap(sel));
    } else {
      cfgSet("capture.timezone", "");
      const disp = document.createElement("input");
      disp.className = "input is-small";
      disp.type = "text";
      disp.disabled = true;
      disp.value = detected ? `${detected}  (auto-detected)`
                            : "host system clock  (no location set)";
      control.appendChild(disp);
    }
  }
  cb.onchange = render;
  render();

  wrap.appendChild(toggle);
  wrap.appendChild(control);
  return wrap;
}

function extractVarName(value) {
  const m = /^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$/.exec(value || "");
  return m ? m[1] : null;
}

function passwordField(path, opts) {
  opts = opts || {};
  // Never shows or accepts a literal secret - only ${VAR_NAME} references.
  // The dropdown lists REOLINK_PASSWORD* variables this server already has
  // loaded from .env (names only; the actual values never reach the
  // browser). "Custom" covers a variable you haven't added to .env yet.
  const wrap = document.createElement("div");
  wrap.className = "pw-field";

  const current = cfgGet(path, "");
  const currentVar = extractVarName(current);
  const known = [...(opts.vars || state.passwordVars || [])];
  if (currentVar && !known.includes(currentVar)) known.push(currentVar);

  const select = document.createElement("select");
  select.setAttribute("aria-label", "Password variable");
  known.forEach(name => {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = "${" + name + "}";
    if (name === currentVar) opt.selected = true;
    select.appendChild(opt);
  });
  // opts.allowNone: an empty value is a real choice here (e.g. a broker with
  // no login), so offer it explicitly rather than as a blank "Custom" — a
  // blank Custom looked like "not filled in yet" even with a variable listed.
  const isNone = !!opts.allowNone && !current;
  if (opts.allowNone) {
    const noneOpt = document.createElement("option");
    noneOpt.value = "__none__";
    noneOpt.textContent = "No password";
    if (isNone) noneOpt.selected = true;
    select.insertBefore(noneOpt, select.firstChild);
  }
  const customOpt = document.createElement("option");
  customOpt.value = "__custom__";
  customOpt.textContent = "Custom variable name…";
  if (!currentVar && !isNone) customOpt.selected = true;
  select.appendChild(customOpt);

  const customInput = document.createElement("input");
  customInput.className = "input is-small";
  customInput.type = "text";
  customInput.placeholder = opts.placeholder || "REOLINK_PASSWORD_...";
  customInput.style.display = (currentVar || isNone) ? "none" : "block";
  if (!currentVar && current) customInput.value = current.replace(/^\$\{|\}$/g, "");

  select.onchange = () => {
    if (select.value === "__none__") {
      customInput.style.display = "none";
      cfgSet(path, "");
    } else if (select.value === "__custom__") {
      customInput.style.display = "block";
      customInput.oninput();
    } else {
      customInput.style.display = "none";
      cfgSet(path, "${" + select.value + "}");
    }
  };
  customInput.oninput = () => {
    const name = customInput.value.trim();
    cfgSet(path, name ? "${" + name + "}" : "");
  };

  wrap.appendChild(selectWrap(select));
  wrap.appendChild(customInput);
  return wrap;
}

function tagCheckGroup(path, allTags) {
  const group = document.createElement("div");
  group.className = "cfg-check-group";
  const current = cfgGet(path, []) || [];
  allTags.forEach(tag => {
    const label = document.createElement("label");
    label.className = "checkbox";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = current.includes(tag);
    cb.onchange = () => {
      let arr = cfgGet(path, []) || [];
      arr = cb.checked ? [...new Set([...arr, tag])] : arr.filter(t => t !== tag);
      cfgSet(path, arr);
    };
    label.appendChild(cb);
    label.appendChild(document.createTextNode(tag));
    group.appendChild(label);
  });
  return group;
}

// App Settings / Cameras split. The tab bar and #cfg-tab-body shell are built
// once per Config page load; renderConfigTab() rebuilds just the body every
// time the active tab changes (or the underlying data does), so it's the one
// that gets called by tab clicks — never renderConfig(), which refetches
// GET /api/config and would silently discard unsaved edits.
const CONFIG_TABS = [["app", "App Settings"], ["cameras", "Cameras"]];

// Restart-reconnect timings. The web service defers writing the restart trigger
// by ~1.5s (RESTART_DELAY in app.py) so the HTTP response can reach us first,
// and systemd takes a moment more. Probing before that window closes would get an answer
// from the old process that is about to die, and reload us into a page that is
// immediately cut off - so wait it out before the first probe.
const RESTART_GRACE_MS = 2500;
const RESTART_POLL_MS = 1000;
const RESTART_PROBE_TIMEOUT_MS = 2000;
const RESTART_GIVE_UP_MS = 45000;

function sleep(ms) { return new Promise(resolve => setTimeout(resolve, ms)); }

// Polls until the web service is serving again. /api/auth is the probe because
// it is deliberately unauthenticated and cheap - any answer at all means Flask
// is back. Returns the probe's JSON (truthy; carries capture_active_since), or
// false if it never comes back, so the caller can tell the user rather than
// spinning forever.
async function waitForServerBack() {
  await sleep(RESTART_GRACE_MS);
  const deadline = Date.now() + RESTART_GIVE_UP_MS;
  while (Date.now() < deadline) {
    const ctl = new AbortController();
    const probeTimer = setTimeout(() => ctl.abort(), RESTART_PROBE_TIMEOUT_MS);
    try {
      // no-store so a cached 200 can't be mistaken for the service being up.
      const res = await fetch("/api/auth?capture=1", {cache: "no-store", signal: ctl.signal});
      if (res.ok) return await res.json();
    } catch (e) {
      // Connection refused/aborted while the service is down - keep waiting.
    } finally {
      clearTimeout(probeTimer);
    }
    await sleep(RESTART_POLL_MS);
  }
  return false;
}

function renderConfigForm(area) {
  const wrap = document.createElement("div");
  wrap.id = "cfg-view";

  const tabBar = document.createElement("div");
  tabBar.className = "pills cfg-tabs";
  CONFIG_TABS.forEach(([key, label]) => {
    const btn = document.createElement("button");
    btn.className = "button is-small is-rounded pill" + (state.configTab === key ? " active" : "");
    btn.dataset.tab = key;
    btn.textContent = label;
    btn.onclick = () => {
      state.configTab = key;
      tabBar.querySelectorAll(".pill").forEach(p => p.classList.remove("active"));
      btn.classList.add("active");
      renderConfigTab();
    };
    tabBar.appendChild(btn);
  });
  wrap.appendChild(tabBar);

  const tabBody = document.createElement("div");
  tabBody.id = "cfg-tab-body";
  wrap.appendChild(tabBody);

  area.innerHTML = "";
  area.appendChild(wrap);

  renderConfigTab();
  // Dirty = the config now differs from this snapshot. Taken AFTER the first
  // render (and after migrateConfig ran at load), so what the screen shows,
  // not what the file held, is the baseline: opening the page is never a change.
  state.cfgSnapshot = M.snapshotConfig(state.configData);
  // Edits arrive as input/change events bubbling up from the fields; buttons
  // that reshape the config (add/remove camera) call renderConfigTab(), which
  // refreshes the indicator itself.
  wrap.addEventListener("input", updateCfgDirty);
  wrap.addEventListener("change", updateCfgDirty);

  // The save/restart bar lives in #cfg-footer, a flex sibling of #player-area
  // (not inside the scrolling content) so it's always visible at the bottom
  // without ever overlapping content as you scroll through a long form.
  const footer = document.getElementById("cfg-footer");
  footer.innerHTML = "";
  footer.classList.add("visible");

  const msg = document.createElement("span");
  msg.className = "cfg-msg";

  const dirtyEl = h("span", {id: "cfg-dirty", class: "cfg-dirty", text: "Unsaved changes", hidden: true});

  const saveBtn = document.createElement("button");
  saveBtn.className = "button is-small is-primary";
  saveBtn.textContent = "Save config";
  saveBtn.onclick = async () => {
    msg.className = "cfg-msg";
    msg.textContent = "Saving…";
    try {
      const res = await fetch("/api/config", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(state.configData),
      });
      const data = await res.json();
      if (data.error) {
        msg.className = "cfg-msg error";
        msg.textContent = data.error + (data.problems ? ": " + data.problems.join("; ") : "");
      } else {
        const warns = data.warnings || [];
        msg.className = warns.length ? "cfg-msg error" : "cfg-msg ok";
        msg.textContent = (warns.length ? "Saved, but: " + warns.join(" ") + " " : "")
          + (data.note || "Saved.");
        // Saved: what's on screen is now what's on disk.
        state.cfgSnapshot = M.snapshotConfig(state.configData);
        updateCfgDirty();
      }
    } catch (e) {
      msg.className = "cfg-msg error";
      msg.textContent = "Save failed: " + e;
    }
  };

  const restartBtn = document.createElement("button");
  restartBtn.className = "button is-small";
  restartBtn.textContent = "Restart services";
  restartBtn.title = "Restarts reolapse-capture and reolapse-web (systemd deployments only) "
    + "so saved changes take effect without a manual restart";
  restartBtn.onclick = async () => {
    // A restart reloads the page, so unsaved edits would go with it.
    if (configDirty() && !confirm("You have unsaved Config changes. A restart will not include them "
                                  + "and they will be lost. Restart anyway?")) return;
    if (!confirm("Restart the capture and web services now? The page will briefly disconnect.")) return;
    restartBtn.disabled = true;
    restartBtn.textContent = "Restarting…";
    msg.className = "cfg-msg";
    msg.textContent = "";
    let note = "Services restarting…";
    let captureBefore = null;
    try {
      const res = await fetch("/api/restart", {method: "POST"});
      const data = await res.json();
      if (data.error) {
        // Nothing was restarted (the capture restart failed before the web
        // service scheduled its own), so there is nothing to wait for.
        msg.className = "cfg-msg error";
        msg.textContent = data.error;
        restartBtn.disabled = false;
        restartBtn.textContent = "Restart services";
        return;
      }
      note = data.note || note;
      captureBefore = data.capture_active_since || null;
    } catch (e) {
      // The web service restarting itself can drop this very connection -
      // that's the expected outcome here, not a failure.
    }
    // A restart really is in flight now. The note above promises the page will
    // come back by itself, so actually deliver that rather than leaving the
    // user on a stale page: wait for the service to answer, then reload.
    msg.className = "cfg-msg ok";
    msg.textContent = note + " Reconnecting…";
    const back = await waitForServerBack();
    if (back) {
      // Say whether capture really restarted: its active-since time moves
      // when it did. Brief pause so the line is readable before the reload.
      const since = back.capture_active_since || null;
      if (since && since !== captureBefore) {
        msg.textContent = "Capture restarted at " + since + ". Reloading…";
      } else if (since) {
        msg.className = "cfg-msg error";
        msg.textContent = "Capture's start time did not change (" + since
          + ") - it may not have restarted. Reloading…";
      } else {
        msg.textContent = "Services restarted. Reloading…";
      }
      await sleep(2500);
      state.cfgSnapshot = null;   // the user already agreed to lose any unsaved edits
      location.reload();
      return;
    }
    msg.className = "cfg-msg error";
    msg.textContent = "The web service hasn't come back. Check it with "
      + "`systemctl status reolapse-web` on the host, then refresh this page.";
    restartBtn.disabled = false;
    restartBtn.textContent = "Restart services";
  };

  footer.appendChild(saveBtn);
  footer.appendChild(restartBtn);
  footer.appendChild(dirtyEl);
  footer.appendChild(msg);
}

function updateCfgDirty() {
  const el = document.getElementById("cfg-dirty");
  if (el) el.hidden = !M.isDirty(state.cfgSnapshot, state.configData);
}

// A page reload or tab close would lose unsaved Config edits too.
window.addEventListener("beforeunload", e => {
  if (configDirty()) { e.preventDefault(); e.returnValue = ""; }
});

// Rebuilds #cfg-tab-body for the active tab. Always a full rebuild rather
// than caching sections and toggling display — several sections (the
// per-camera hint text in particular) are computed from *global* config
// values at build time, so a card built before you edited, say, the global
// capture interval would keep showing the stale number until this runs
// again. Cheap: nine sections, no network. Safe: every field writes through
// to state.configData on input/change via cfgSet, so the DOM is never the
// source of truth and a rebuild can't lose an edit — only transient,
// non-field state (an in-progress network scan, a typed-but-unsubmitted
// passcode) resets, which is the correct tradeoff for both.
function renderConfigTab() {
  const body = document.getElementById("cfg-tab-body");
  body.innerHTML = "";
  if (state.configTab === "cameras") {
    body.appendChild(buildCamerasTab());
  } else {
    body.appendChild(buildCaptureSection());
    body.appendChild(buildStorageSection());
    body.appendChild(buildDailyVideoSection());
    body.appendChild(buildYearlySection());
    body.appendChild(buildEventsSection());
    body.appendChild(buildEventsVideoSection());
    body.appendChild(buildWebappSection());
    body.appendChild(buildMqttSection());
    body.appendChild(buildSecuritySection());
  }
  updateCfgDirty();
}

function buildSecuritySection() {
  const sec = document.createElement("div");
  sec.className = "cfg-section";
  const enabled = state.authEnabled;
  sec.innerHTML = `<h3>Config page access</h3>`;
  sec.appendChild(richText(h("div", {class: "cfg-hint-block"}),
    (enabled
      ? "A passcode is protecting this page and its network-scan / config-write "
        + "endpoints. Video browsing stays open to anyone on the LAN."
      : "This page can rewrite `config.yaml` and scan your network, "
        + "but is currently **open to anyone on the LAN**. Set a "
        + "passcode to gate it (video browsing stays open either way).")
    + " The passcode is stored only as a salted hash in `config.yaml` — "
    + "the value you type is never saved anywhere in the clear."));

  const msg = document.createElement("div");
  msg.className = "cfg-msg";

  const pwInput = document.createElement("input");
  pwInput.className = "input is-small";
  pwInput.type = "password";
  pwInput.placeholder = enabled ? "New passcode" : "Passcode (min 4 chars)";

  const post = async (payload, confirmText) => {
    if (confirmText && !confirm(confirmText)) return;
    // Success re-fetches the config to show the new locked/open state, which
    // would drop any unsaved edits - so ask before sending, not after.
    if (!confirmDiscardConfig("Continue")) return;
    msg.className = "cfg-msg";
    msg.textContent = "Working…";
    try {
      const res = await fetch("/api/auth/passcode", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) {
        msg.className = "cfg-msg error";
        msg.textContent = data.error || "Failed.";
        return;
      }
      renderConfig();   // reflect the new locked/open state
    } catch (e) {
      msg.className = "cfg-msg error";
      msg.textContent = "Failed: " + e;
    }
  };

  const setBtn = document.createElement("button");
  setBtn.className = "button is-small is-primary";
  setBtn.textContent = enabled ? "Change passcode" : "Set passcode";
  setBtn.onclick = () => {
    if (!pwInput.value || pwInput.value.length < 4) {
      msg.className = "cfg-msg error";
      msg.textContent = "Passcode must be at least 4 characters.";
      return;
    }
    post({passcode: pwInput.value},
         enabled ? "Change the passcode? All current sessions will be logged out." : null);
  };

  const row = document.createElement("div");
  row.className = "cfg-login-row";
  row.appendChild(pwInput);
  row.appendChild(setBtn);

  if (enabled) {
    const lockBtn = document.createElement("button");
    lockBtn.className = "button is-small";
    lockBtn.textContent = "Lock now";
    lockBtn.title = "Log out this browser; you'll need the passcode again to reopen Config.";
    lockBtn.onclick = async () => {
      if (!confirmDiscardConfig("Lock the page")) return;
      try { await fetch("/api/auth/logout", {method: "POST"}); } catch (e) {}
      renderConfig();
    };
    const removeBtn = document.createElement("button");
    removeBtn.className = "button is-small is-danger is-outlined";
    removeBtn.textContent = "Remove passcode";
    removeBtn.title = "Disable the gate — the Config page becomes open to anyone on the LAN.";
    removeBtn.onclick = () => post({clear: true},
      "Remove the passcode? The Config page will be open to anyone on the LAN.");
    row.appendChild(lockBtn);
    row.appendChild(removeBtn);
  }

  sec.appendChild(row);
  sec.appendChild(msg);
  return sec;
}

// The Cameras tab: intro hint, a picker + "+ Add" side by side, the selected
// camera's card, then network discovery. Camera selection is by index, not
// name — config field paths are index-based (cameras.${i}.name) and names
// are user-editable and transiently non-unique (every "+ Add" starts a
// camera out named "new-camera"; validate_config only catches duplicates at
// save) — so state.configCameraIndex, not the camera's name, is the source
// of truth for which card is showing.
function buildCamerasTab() {
  const sec = document.createElement("div");
  sec.className = "cfg-section";
  sec.innerHTML = `<h3>Cameras</h3>`;
  sec.appendChild(richText(h("div", {class: "cfg-hint-block"}),
    "Every camera's password is a reference to a variable in `.env`, never a literal "
    + "value here. Use one `REOLINK_PASSWORD` for everything, or add more variables named "
    + "`REOLINK_PASSWORD_<anything>` (e.g. `REOLINK_PASSWORD_NVR`, `REOLINK_PASSWORD_BACKYARD`) "
    + "if your devices use different accounts — each camera below picks which one it uses."));

  const cams = state.configData.cameras || [];
  if (state.configCameraIndex > cams.length - 1) {
    state.configCameraIndex = Math.max(0, cams.length - 1);
  }

  const pickerRow = document.createElement("div");
  pickerRow.className = "cfg-camera-picker-row";
  pickerRow.appendChild(cameraPicker({
    id: "config-camera-select",
    ariaLabel: "Camera",
    cameras: cams.map((cam, i) => ({value: String(i), label: cam.name || `Camera ${i + 1}`})),
    selected: String(state.configCameraIndex),
    emptyLabel: "No cameras configured",
    onSelect: value => { state.configCameraIndex = parseInt(value, 10); renderConfigTab(); },
  }));

  const addBtn = document.createElement("button");
  addBtn.className = "button is-small";
  addBtn.textContent = "+ Add camera manually";
  addBtn.onclick = () => {
    if (!state.configData.cameras) state.configData.cameras = [];
    state.configData.cameras.push({
      name: "new-camera", host: "", channel: 0, username: "admin",
      password: "${REOLINK_PASSWORD}", https: true, verify_ssl: false,
    });
    state.configCameraIndex = state.configData.cameras.length - 1;
    renderConfigTab();
  };
  pickerRow.appendChild(addBtn);
  sec.appendChild(pickerRow);

  if (cams.length) {
    sec.appendChild(renderCameraCard(state.configCameraIndex));
  }

  sec.appendChild(buildDiscoverySection());
  return sec;
}

// One camera's editable card. Renaming a camera doesn't live-update the
// picker label above until the next re-render — same as the card's own
// header, which is equally static (title.textContent is set once here, not
// wired to the Name input's oninput).
function renderCameraCard(i) {
  const cams = state.configData.cameras || [];
  const cam = cams[i];

  const card = document.createElement("div");
  card.className = "cfg-camera-card";

  const head = document.createElement("div");
  head.className = "cfg-camera-head";
  const title = document.createElement("strong");
  title.textContent = cam.name || `Camera ${i + 1}`;
  const rm = document.createElement("button");
  rm.className = "button is-small is-danger is-outlined";
  rm.textContent = "Remove";
  rm.onclick = () => {
    cams.splice(i, 1);
    state.configCameraIndex = Math.max(0, Math.min(state.configCameraIndex, cams.length - 1));
    renderConfigTab();
  };
  head.appendChild(title);
  head.appendChild(rm);
  card.appendChild(head);

  card.appendChild(fieldRow("Name", "Used in folder and file names for this camera's snapshots and "
    + "videos (data/snapshots/<name>/...) — letters, digits, and dashes only, no spaces.",
    textField(`cameras.${i}.name`)));
  card.appendChild(fieldRow("Host", "The device ReoLapse talks to for this camera: either the camera's "
    + "own IP (full resolution, no NVR dependency), or your NVR's IP if you'd rather pull every camera "
    + "through one device and credential.", textField(`cameras.${i}.host`)));
  card.appendChild(fieldRow("Channel", "0 when Host above is the camera itself. When Host is an NVR, "
    + "this is that camera's channel number on it (check the NVR's own UI, or use Discover below).",
    numberField(`cameras.${i}.channel`, {default: 0})));
  card.appendChild(fieldRow("Username", "The login name for this camera/NVR account. A dedicated, "
    + "least-privilege account is safer than reusing your admin login.", textField(`cameras.${i}.username`)));
  card.appendChild(fieldRow("Password", "Which .env variable holds this camera's password. Add the real "
    + "value there — never here. Different cameras can use different variables if they don't share an "
    + "account.", passwordField(`cameras.${i}.password`), true));
  card.appendChild(fieldRow("HTTPS", "Talk to this device over HTTPS instead of plain HTTP. Current "
    + "Reolink firmware generally requires it.", checkboxField(`cameras.${i}.https`, {default: true})));
  card.appendChild(fieldRow("Verify SSL cert", "Checks the device's TLS certificate against trusted "
    + "authorities before trusting it. Leave this off — Reolink devices ship self-signed certificates, "
    + "which would otherwise always fail this check.",
    checkboxField(`cameras.${i}.verify_ssl`, {default: false})));

  card.appendChild(buildCameraScheduleSection(i));
  card.appendChild(buildCameraEventsSection(i));

  if (cam.ptz_home) {
    const hint = document.createElement("div");
    hint.className = "cfg-hint cfg-gap";
    hint.textContent = "This camera has a PTZ home-position quarantine configured "
      + "— not editable here yet; edit config.yaml directly to change it "
      + "(it will be preserved as-is when you save from this page).";
    card.appendChild(hint);
  }

  return card;
}

// Per-camera capture schedule. Each field falls back to the global setting, so
// the defaults shown here are the global ones — what this camera does today.
// Touching a field pins it for this camera only.
function buildCameraScheduleSection(i) {
  const gEnabled = cfgGet("capture.daylight_window.enabled", false);
  const gMode = cfgGet("capture.daylight_window.mode", "day");
  const gBuffer = cfgGet("capture.daylight_window.buffer_minutes", 0);
  const gInterval = cfgGet("capture.interval_seconds", 60);

  const box = document.createElement("div");
  box.className = "cfg-subsection";
  const heading = document.createElement("h4");
  heading.textContent = "Capture schedule";
  box.appendChild(heading);
  const intro = document.createElement("div");
  intro.className = "cfg-hint-block";
  intro.textContent = "These start out following the global capture settings. Change one and it "
    + "applies to this camera only — useful for pointing a single camera at the dark hours "
    + "(overnight wildlife, a moonrise) while the rest keep shooting daylight.";
  box.appendChild(intro);

  box.appendChild(fieldRow("Auto daylight window",
    "Capture around real sunrise/sunset for this camera instead of a fixed clock window. "
    + `Global setting is currently ${gEnabled ? "on" : "off"}.`,
    checkboxField(`cameras.${i}.daylight_window.enabled`, {default: gEnabled})));

  const modeRow = fieldRow("Window mode",
    "\"day\" captures during daylight; \"night\" captures the opposite — the dark hours only. "
    + "A night spans midnight and is saved as one continuous video (built automatically ~5 min "
    + "after this camera's dawn window closes), so night videos aren't cut off at midnight.",
    selectField(`cameras.${i}.daylight_window.mode`, ["day", "night"], {default: gMode}));
  box.appendChild(modeRow);

  const bufferRow = fieldRow("Daylight buffer (minutes)",
    "In day mode, widens the window by this many minutes each side (start before sunrise, stop "
    + "after sunset). In night mode it's the inverse — trims that much twilight off each end.",
    numberField(`cameras.${i}.daylight_window.buffer_minutes`, {default: gBuffer, min: 0}));
  box.appendChild(bufferRow);

  box.appendChild(fieldRow("Capture interval (seconds)",
    "How often to grab a frame from this camera. A night camera covering the dark hours adds "
    + "roughly as many hours again as a daytime one, so a slower interval here is the simplest "
    + `way to keep disk growth flat. Global setting is ${gInterval}s; minimum is 10s.`,
    numberField(`cameras.${i}.interval_seconds`, {default: gInterval, min: 10})));

  // Mode and buffer only mean anything while the daylight window is on.
  const syncVisibility = (on) => {
    modeRow.style.display = on ? "" : "none";
    bufferRow.style.display = on ? "" : "none";
  };
  syncVisibility(cfgGet(`cameras.${i}.daylight_window.enabled`, gEnabled));
  const toggle = box.querySelector('input[type="checkbox"]');
  if (toggle) toggle.addEventListener("change", () => syncVisibility(toggle.checked));

  return box;
}

// Per-camera opt-out from weather/lunar events. Kept out of the schedule
// section above because it isn't a schedule — it decides whether this camera
// reacts to events at all.
function buildCameraEventsSection(i) {
  const anyEvents = cfgGet("events.weather_enabled", false)
    || cfgGet("events.lunar_enabled", false)
    || cfgGet("events.season_enabled", false);
  const burstTags = cfgGet("events.burst_tags", []) || [];
  const tagList = burstTags.length ? burstTags.join(" or ") : "a burst";
  const gInclude = cfgGet("daily_video.include_events", false);

  const box = document.createElement("div");
  box.className = "cfg-subsection";
  const heading = document.createElement("h4");
  heading.textContent = "Weather events";
  box.appendChild(heading);

  if (!anyEvents) {
    const off = document.createElement("div");
    off.className = "cfg-hint-block";
    off.textContent = "No event tagging is switched on for this setup yet — see the Events "
      + "section further down this page. This setting takes effect once it is.";
    box.appendChild(off);
  }

  box.appendChild(fieldRow("Follow weather events",
    `On: this camera speeds up to the burst interval while a ${tagList} tag is active, and gets `
    + "its own event clip for each of those spans. Off: it ignores events entirely — it holds "
    + "its normal capture interval through the storm and no event clips are built from its "
    + "frames. Turn it off for a camera the weather isn't visible from — indoors, a doorway, a "
    + "tight framing — where the extra frames are just disk and the clip is a video of nothing "
    + "happening. Frames still get tagged either way, so the metadata stays complete.",
    checkboxField(`cameras.${i}.events_enabled`, {default: true})));

  const inclRow = fieldRow("Include event frames in daily video",
    "Overrides the global Daily video setting for this camera only. Off leaves this camera's "
    + `burst frames out of its daily video; on weaves them in. The global setting is currently `
    + `${gInclude ? "on" : "off"}, and this follows it until you touch this checkbox. Only `
    + "applies while Follow weather events above is on — a camera that ignores events never "
    + "captured anything extra to leave out.",
    checkboxField(`cameras.${i}.include_events_in_daily`, {default: gInclude}));
  box.appendChild(inclRow);

  // Meaningless while this camera ignores events — same pattern as the mode /
  // buffer rows in the Capture schedule section above.
  const eventsToggle = box.querySelector('input[type="checkbox"]');
  const syncVisibility = (on) => { inclRow.style.display = on ? "" : "none"; };
  syncVisibility(cfgGet(`cameras.${i}.events_enabled`, true));
  if (eventsToggle) eventsToggle.addEventListener("change", () => syncVisibility(eventsToggle.checked));

  return box;
}

function buildDiscoverySection() {
  const box = document.createElement("div");
  box.className = "cfg-discover";
  box.innerHTML = `<div class="cfg-hint-block">Scan the local network for
    Reolink cameras/NVRs. This only probes devices — nothing is added to
    your config until you identify one with credentials and click Add.</div>`;

  const scanBtn = document.createElement("button");
  scanBtn.className = "button is-small";
  scanBtn.textContent = "Scan network";
  const results = document.createElement("div");
  results.className = "cfg-discover-list";

  scanBtn.onclick = async () => {
    scanBtn.disabled = true;
    scanBtn.textContent = "Scanning…";
    results.innerHTML = "";
    try {
      const res = await fetch("/api/discover", {
        method: "POST", headers: {"Content-Type": "application/json"}, body: "{}",
      });
      const data = await res.json();
      if (!data.found || !data.found.length) {
        results.appendChild(h("div", {class: "cfg-hint", text: `No Reolink devices found on ${data.subnet}.0/24.`}));
      } else {
        data.found.forEach(dev => results.appendChild(buildDiscoveredDeviceItem(dev)));
      }
    } catch (e) {
      results.appendChild(h("div", {class: "cfg-hint", text: `Scan failed: ${e}`}));
    }
    scanBtn.disabled = false;
    scanBtn.textContent = "Scan network";
  };

  box.appendChild(scanBtn);
  box.appendChild(results);
  return box;
}

function buildDiscoveredDeviceItem(dev) {
  const item = document.createElement("div");
  item.className = "cfg-discover-item";

  const row = document.createElement("div");
  row.className = "cfg-discover-row";
  const label = document.createElement("span");
  label.textContent = `${dev.ip} (${dev.https ? "https" : "http"})`;
  const expandBtn = document.createElement("button");
  expandBtn.className = "button is-small";
  expandBtn.textContent = "Identify & add";
  row.appendChild(label);
  row.appendChild(expandBtn);
  item.appendChild(row);

  const detail = document.createElement("div");
  detail.className = "cfg-discover-detail";
  const userInput = document.createElement("input");
  userInput.className = "input is-small";
  userInput.type = "text";
  userInput.placeholder = "username";
  const passInput = document.createElement("input");
  passInput.className = "input is-small";
  passInput.type = "password";
  passInput.placeholder = "password";
  detail.appendChild(userInput);
  detail.appendChild(passInput);

  const idBtn = document.createElement("button");
  idBtn.className = "button is-small";
  idBtn.textContent = "Identify";
  const idResult = document.createElement("div");
  idResult.className = "cfg-discover-result";

  idBtn.onclick = async () => {
    const username = userInput.value, password = passInput.value;
    if (!username || !password) {
      idResult.replaceChildren(h("div", {class: "cfg-hint", text: "Enter username and password first."}));
      return;
    }
    idBtn.disabled = true;
    idBtn.textContent = "Identifying…";
    idResult.innerHTML = "";
    try {
      const res = await fetch("/api/discover/identify", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({host: dev.ip, username, password, https: dev.https}),
      });
      const data = await res.json();
      if (data.error) {
        idResult.replaceChildren(h("div", {class: "cfg-hint", text: String(data.error)}));
      } else {
        const infoLine = document.createElement("div");
        infoLine.className = "cfg-hint";
        infoLine.textContent = `${data.model || "Unknown model"} — ${data.name || dev.ip}`;
        idResult.appendChild(infoLine);
        const channels = (data.channels && data.channels.length)
          ? data.channels : [{channel: 0, name: data.name || dev.ip}];
        channels.forEach(ch => {
          const addBtn = document.createElement("button");
          addBtn.className = "button is-small is-primary";
          addBtn.textContent = `Add ch.${ch.channel}${ch.name ? " (" + ch.name + ")" : ""}`;
          addBtn.onclick = () => {
            const slug = (ch.name || `cam-${dev.ip.split(".").pop()}`)
              .toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "");
            const varName = "REOLINK_PASSWORD_" + slug.toUpperCase().replace(/-/g, "_");
            if (!state.configData.cameras) state.configData.cameras = [];
            state.configData.cameras.push({
              name: slug || `cam-${dev.ip.split(".").pop()}`,
              host: dev.ip, channel: ch.channel, username,
              password: "${" + varName + "}",
              https: dev.https, verify_ssl: false,
            });
            state.configCameraIndex = state.configData.cameras.length - 1;
            renderConfigTab();
          };
          idResult.appendChild(addBtn);
        });
      }
    } catch (e) {
      idResult.replaceChildren(h("div", {class: "cfg-hint", text: `Identify failed: ${e}`}));
    }
    idBtn.disabled = false;
    idBtn.textContent = "Identify";
  };
  detail.appendChild(idBtn);
  detail.appendChild(idResult);
  item.appendChild(detail);

  expandBtn.onclick = () => detail.classList.toggle("open");
  return item;
}

function buildCaptureSection() {
  const sec = document.createElement("div");
  sec.className = "cfg-section";
  sec.innerHTML = `<h3>Capture</h3>`;
  sec.appendChild(fieldRow("Time zone", "Used for capture timing and day boundaries. Auto-detected from your "
    + "location (ZIP or latitude/longitude in Weather & astronomy below) by default. Tick \"Set manually\" to pick "
    + "a zone yourself — handy if auto-detection is wrong or you haven't set a location.",
    timezoneField(), true));
  sec.appendChild(fieldRow("Interval (seconds)", "How often each camera grabs a snapshot. This is the biggest "
    + "lever on both video smoothness and disk use — 60s (one frame/minute) gives a ~48s daily video at 30fps; "
    + "halving it doubles frame count, storage, and video length alike. Minimum 10s — faster polling risks "
    + "overloading the camera/NVR.",
    numberField("capture.interval_seconds", {default: 60, min: 10})));
  sec.appendChild(fieldRow("Auto daylight window",
    "Instead of a fixed clock window, computes actual sunrise/sunset for your location each day and captures "
    + "only within it (plus the buffer below). Useful for cameras that switch to IR/black-and-white at night — "
    + "this keeps those frames out of the timelapse. Overrides Start/End time below when on; needs a location "
    + "(ZIP or lat/lon) set in Weather & astronomy tagging.",
    checkboxField("capture.daylight_window.enabled", {default: false})));
  sec.appendChild(fieldRow("Window mode",
    "With Auto daylight window on: \"day\" captures during daylight (the default); \"night\" captures the "
    + "opposite — the dark hours only. A night spans midnight and is saved as one continuous video (built "
    + "automatically ~5 min after the dawn window closes), so you get night-only timelapses that aren't cut off "
    + "at midnight.",
    selectField("capture.daylight_window.mode", ["day", "night"], {default: "day"})));
  sec.appendChild(fieldRow("Daylight buffer (minutes)",
    "In day mode, widens the window by this many minutes each side (start before sunrise, stop after sunset). "
    + "In night mode it's the inverse — trims that much twilight off each end of the night. Only matters when "
    + "Auto daylight window above is on.",
    numberField("capture.daylight_window.buffer_minutes", {default: 0})));
  sec.appendChild(fieldRow("Start time (HH:MM)", "Fixed daily start time for capture, e.g. \"05:30\". Empty "
    + "means capture all day. Ignored whenever Auto daylight window above is on.",
    textField("capture.start_time", {placeholder: "05:30"})));
  sec.appendChild(fieldRow("End time (HH:MM)", "Fixed daily stop time for capture, e.g. \"21:30\". Ignored "
    + "whenever Auto daylight window above is on.",
    textField("capture.end_time", {placeholder: "21:30"})));
  return sec;
}

function buildStorageSection() {
  const sec = document.createElement("div");
  sec.className = "cfg-section";
  sec.innerHTML = `<h3>Storage</h3>`;
  sec.appendChild(fieldRow("Keep snapshots (days)",
    "How long to keep a day's raw snapshot images after its daily video has been built. Once a day's video "
    + "exists, its source frames are just disk space — this prunes them after the given number of days so "
    + "storage doesn't grow forever. 0 keeps every snapshot indefinitely.",
    numberField("storage.keep_snapshots_days", {default: 4})));
  sec.appendChild(fieldRow("Clean up failed builds after (hours)",
    "A build that's killed partway (a reboot, running out of memory, a full disk) leaves its working "
    + "folder, often several GB, and a half-written video behind. Each build deletes leftovers older "
    + "than this, and never while another build is running. 0 turns the cleanup off.",
    numberField("storage.stale_build_cleanup_hours", {default: 24, min: 0})));
  sec.appendChild(fieldRow("Wait for a running build (minutes)",
    "Only one build runs at a time. Automatic builds (the nightly timers and night-mode builds) wait this "
    + "long for a running build to finish before giving up. A build you start by hand from a terminal "
    + "doesn't wait unless you pass --wait.",
    numberField("storage.build_lock_wait_minutes", {default: 360, min: 1, max: 1440})));
  return sec;
}

function buildDailyVideoSection() {
  const sec = document.createElement("div");
  sec.className = "cfg-section";
  sec.innerHTML = `<h3>Daily video</h3>`;
  sec.appendChild(fieldRow("Include event frames",
    "While a storm or snow burst is active, capture speeds up to the burst interval, so those "
    + "minutes end up far denser than the rest of the day and the daily video crawls through them. "
    + "Off (the default) leaves frames captured inside an active burst out of the daily video — "
    + "they still get their own clip on the Events tab, still count toward the yearly video's "
    + "frame archive, and are still on disk. On weaves them into the daily video as before. "
    + "Individual cameras can override this under their Weather events section.",
    checkboxField("daily_video.include_events", {default: false})));
  sec.appendChild(fieldRow("Frame rate (fps)", "Playback speed of the rendered video, in frames per second. "
    + "Doesn't change how many snapshots are captured — just how quickly they play back. Higher fps means a "
    + "shorter, faster-paced video from the same day's frames.",
    numberField("daily_video.fps", {default: 30})));
  sec.appendChild(fieldRow("Quality (CRF)", "x264's Constant Rate Factor — the main video quality/file-size "
    + "knob, roughly logarithmic: lower numbers mean higher quality and bigger files, higher numbers mean more "
    + "compression artifacts and smaller files. There's no fixed unit; each step up or down roughly halves or "
    + "doubles the file size. 18-23 is the commonly recommended \"visually lossless to very good\" range for "
    + "x264 — 18 looks close to the source but costs more disk, 23 is noticeably more compressed but much "
    + "smaller. This project defaults to 20 as a middle ground.",
    numberField("daily_video.crf", {default: 20})));
  sec.appendChild(fieldRow("Encode preset", "x264's speed-vs-compression tradeoff during encoding. Slower "
    + "presets (toward veryslow) spend more CPU time finding a smaller file at the same Quality (CRF) above; "
    + "faster presets (toward ultrafast) encode quicker but produce a larger file for the same quality. This "
    + "only affects encode time and file size — not the frame rate or resolution of the result. \"medium\" is "
    + "ffmpeg's own default and a reasonable starting point.",
    selectField("daily_video.preset", X264_PRESETS, {default: "medium"})));
  sec.appendChild(fieldRow("Deflicker window", "Number of neighboring frames averaged together to smooth out "
    + "brightness flicker between snapshots (common with auto-exposure cameras, especially at dawn/dusk or in "
    + "changing cloud cover). Larger windows smooth more but can blur fast lighting changes; 0 disables "
    + "deflickering entirely.",
    numberField("daily_video.deflicker_size", {default: 10})));
  sec.appendChild(sensitivityGroup({
    title: "Video quality",
    intro: "Resolution and streaming bitrate for every video ReoLapse renders — daily, yearly and event "
      + "videos. Takes effect from the next build; rebuild a video to apply it to one that already exists.",
    presets: VIDEO_QUALITY_PRESETS,
    defaultName: "High",
    // What the build uses for a key that isn't in config.yaml.
    defaults: {"daily_video.max_height": 0, "daily_video.max_bitrate_mbps": 30},
    describe: v => {
      const h = Number(v["daily_video.max_height"]);
      const b = Number(v["daily_video.max_bitrate_mbps"]);
      return `${h ? h + "p" : "full resolution"} · ${b ? "up to " + b + " Mbps" : "no bitrate cap"}`;
    },
    rows: [],
  }));
  sec.appendChild(fieldRow("Retention (days)", "Deletes a camera's daily video this many days after its date. "
    + "Unlike snapshots, a pruned daily video can't be rebuilt later — by the time it's pruned, its source "
    + "frames are normally already gone too (see Keep snapshots above). 0 keeps every daily video forever.",
    numberField("daily_video.retention_days", {default: 0})));
  return sec;
}

function buildYearlySection() {
  const sec = document.createElement("div");
  sec.className = "cfg-section";
  sec.innerHTML = `<h3>Yearly video</h3>`;
  sec.appendChild(fieldRow("Start after (days)", "Hold off rendering the yearly video until this many distinct "
    + "days have been archived. A couple of days makes a pointless ~2-second clip, so the default waits until "
    + "there's enough footage to be worth watching. 0 renders as soon as any frames exist. (Building is otherwise "
    + "a weekly job; this just gates it early on.)",
    numberField("yearly.min_days_before_render", {default: 30})));
  sec.appendChild(fieldRow("Archive frames/day", "How many frames per day get pulled aside into a permanent "
    + "archive (separate from the daily snapshots, which get pruned per Storage above). This archive is the "
    + "pool the yearly video is selected from, and is never automatically deleted — archive more than you plan "
    + "to render so you can re-tune Video frames/day below later without losing options.",
    numberField("yearly.archive_frames_per_day", {default: 24})));
  sec.appendChild(fieldRow("Video frames/day", "How many of each day's archived frames actually get used in "
    + "the rendered yearly video — must be less than or equal to Archive frames/day above. E.g. 10/day for a "
    + "365-day year at 30fps renders to about a 2-minute video.",
    numberField("yearly.video_frames_per_day", {default: 10})));
  sec.appendChild(fieldRow("Daylight window", "Restricts which hours of the day are eligible for the yearly "
    + "video, as \"HH:MM-HH:MM\" (e.g. \"08:00-16:30\"), so it doesn't pull dark or IR night frames year-round. "
    + "Empty uses the whole day.",
    textField("yearly.video_window", {placeholder: "08:00-16:30"})));
  sec.appendChild(fieldRow("Frame rate (fps)", "Playback speed of the rendered yearly video, in frames per "
    + "second — same idea as Daily video's Frame rate above.", numberField("yearly.fps", {default: 30})));
  sec.appendChild(fieldRow("Quality (CRF)", "x264 quality for the yearly video — same scale as Daily video's "
    + "Quality (CRF) above: lower is higher quality and bigger file, higher is more compressed and smaller.",
    numberField("yearly.crf", {default: 20})));
  sec.appendChild(fieldRow("Encode preset", "x264 encode speed vs. compression for the yearly video — same "
    + "tradeoff as Daily video's Encode preset above.",
    selectField("yearly.preset", X264_PRESETS, {default: "medium"})));
  sec.appendChild(fieldRow("Deflicker window", "Frames averaged to smooth exposure flicker in the yearly "
    + "video — same idea as Daily video's Deflicker window above, just wider by default since exposure varies "
    + "more day-to-day than minute-to-minute.", numberField("yearly.deflicker_size", {default: 15})));
  sec.appendChild(fieldRow("Retention (years)",
    "Deletes a camera's rendered yearly video once it's older than this many years. The archived frames it "
    + "was built from (see Archive frames/day above) are never deleted by this, so a pruned yearly video can "
    + "always be regenerated later — safe to set low. 0 keeps every yearly video forever.",
    numberField("yearly.retention_years", {default: 0})));
  return sec;
}

// A slider that maps named presets onto a group of raw config numbers. No
// new config key is stored for the choice itself — dragging the slider
// writes the preset's concrete numbers straight into the existing keys, and
// the slider's position is *derived* at every render by matching the current
// raw values against the preset table. A hand-edited config.yaml (or simply
// typing in one of the raw inputs below) that doesn't exactly match a tier
// renders as "Custom" rather than guessing the nearest one — the numbers in
// the file are what runs, and the preset table exists only in the browser.
//
// opts: {
//   title, intro,               // subsection heading + shared intro hint
//   presets: [{name, values: {"cfg.path": number, ...}}],  // Conservative -> Aggressive
//   defaultName,                // tier used as the no-match position; "Balanced" if omitted
//   defaults: {"cfg.path": n},  // optional: what an absent key means, when that
//                               // isn't the default tier's value (i.e. what the
//                               // backend falls back to)
//   describe: (values) => string,  // human-readable summary of a values object,
//                                  // e.g. "CAPE 800 J/kg · rain 0.1 mm · gusts 60 km/h"
//   rows: [{path, row}],        // each path's fieldRow() <div>, in any order
// }
// returns a .cfg-subsection: heading, intro, <input type="range">, a caption
// line, then the raw rows.
function sensitivityGroup(opts) {
  const box = document.createElement("div");
  box.className = "cfg-subsection";

  const heading = document.createElement("h4");
  heading.textContent = opts.title;
  box.appendChild(heading);

  if (opts.intro) {
    const intro = document.createElement("div");
    intro.className = "cfg-hint-block";
    intro.textContent = opts.intro;
    box.appendChild(intro);
  }

  // The default tier (Balanced unless opts.defaultName says otherwise) is the
  // deterministic "no exact match" fallback position (never a nearest-tier
  // guess) and also supplies cfgGet()'s default for each path not covered by
  // opts.defaults — i.e. "the shipped default" a path reads as when absent.
  const defaultName = opts.defaultName || "Balanced";
  const defaultIndex = opts.presets.findIndex(p => p.name === defaultName);
  const paths = Object.keys(opts.presets[0].values);

  const slider = document.createElement("input");
  slider.type = "range";
  slider.className = "sensitivity-slider";
  slider.min = "0";
  slider.max = String(opts.presets.length - 1);
  slider.step = "1";
  box.appendChild(slider);

  const caption = document.createElement("div");
  caption.className = "sensitivity-caption";
  box.appendChild(caption);

  // Plain-English line under the numbers: the tier names alone don't say what
  // you trade away by moving the slider.
  const blurb = document.createElement("div");
  blurb.className = "sensitivity-blurb";
  box.appendChild(blurb);

  function matchPreset() {
    const values = M.presetCurrentValues(state.configData, opts.presets, defaultIndex, opts.defaults);
    const idx = M.matchPresetIndex(opts.presets, values);
    if (idx >= 0) {
      slider.value = String(idx);
      caption.textContent = `${opts.presets[idx].name} — ${opts.describe(opts.presets[idx].values)}`;
      blurb.textContent = opts.presets[idx].blurb || "";
      box.classList.remove("is-custom");
    } else {
      slider.value = String(defaultIndex);
      caption.textContent = `Custom — ${opts.describe(values)}`;
      blurb.textContent = `Hand-tuned values — the slider shows ${defaultName} as a reference point.`;
      box.classList.add("is-custom");
    }
  }

  slider.onchange = () => {
    const preset = opts.presets[parseInt(slider.value, 10)];
    paths.forEach(path => {
      cfgSet(path, preset.values[path]);
      const rowInfo = opts.rows.find(r => r.path === path);
      const input = rowInfo && rowInfo.row.querySelector("input");
      if (input) input.value = preset.values[path];
    });
    matchPreset();
  };

  opts.rows.forEach(r => {
    box.appendChild(r.row);
    const input = r.row.querySelector("input");
    if (input) input.addEventListener("input", matchPreset);
  });

  matchPreset();
  return box;
}

function buildEventsSection() {
  const sec = document.createElement("div");
  sec.className = "cfg-section";
  sec.innerHTML = `<h3>Weather &amp; astronomy tagging</h3>`;

  sec.appendChild(fieldRow("Storm/snow/rain tagging", "Polls NWS alerts (US only) and Open-Meteo for active "
    + "storm/snow/rain conditions, tags matching frames, and can switch capture to the faster Burst interval "
    + "below while a Burst tag is active. Requires a location (ZIP or lat/lon, set below) — if left on without "
    + "one, this tagging is silently skipped and a warning is logged.",
    checkboxField("events.weather_enabled", {default: false})));
  sec.appendChild(fieldRow("Moon event tagging", "Computes real moon events locally (via Skyfield): full, "
    + "blue, and harvest moon, plus blood moon (total lunar eclipse) and partial lunar eclipse. No location "
    + "required — moon phase is the same instant everywhere on Earth; a location is only used to skip tagging "
    + "an eclipse when the Moon isn't actually above your horizon. First use downloads a ~17 MB ephemeris file.",
    checkboxField("events.lunar_enabled", {default: false})));
  sec.appendChild(fieldRow("Season tagging", "Tags every frame and video with the current astronomical season "
    + "(spring/summer/fall/winter). No location required — defaults to Northern Hemisphere; set a location "
    + "below to get correct seasons south of the equator.",
    checkboxField("events.season_enabled", {default: false})));

  const hasLatLon = cfgGet("events.latitude", null) != null;
  const modeRow = document.createElement("div");
  modeRow.className = "cfg-row cfg-row-col";
  const modeLabel = document.createElement("div");
  modeLabel.className = "cfg-label";
  modeLabel.textContent = "Location";
  const radioGroup = document.createElement("div");
  radioGroup.className = "cfg-radio-group";
  const zipRadioLabel = document.createElement("label");
  const zipRadio = document.createElement("input");
  zipRadio.type = "radio"; zipRadio.name = "locmode"; zipRadio.value = "zip";
  zipRadio.checked = !hasLatLon;
  zipRadioLabel.appendChild(zipRadio);
  zipRadioLabel.appendChild(document.createTextNode(" US ZIP code"));
  const latRadioLabel = document.createElement("label");
  const latRadio = document.createElement("input");
  latRadio.type = "radio"; latRadio.name = "locmode"; latRadio.value = "latlon";
  latRadio.checked = hasLatLon;
  latRadioLabel.appendChild(latRadio);
  latRadioLabel.appendChild(document.createTextNode(" Latitude/longitude"));
  radioGroup.appendChild(zipRadioLabel);
  radioGroup.appendChild(latRadioLabel);
  modeRow.appendChild(modeLabel);
  modeRow.appendChild(radioGroup);
  sec.appendChild(modeRow);

  const zipRow = fieldRow("ZIP code", "US ZIP code, resolved to latitude/longitude via zippopotam.us (free, "
    + "no API key). Used by Storm/snow/rain tagging (required), and optionally by Moon event and Season "
    + "tagging above and Auto daylight window in Capture.",
    textField("events.zip", {placeholder: "12345"}));
  const latRow = fieldRow("Latitude", "Decimal degrees (e.g. 38.7906). Use this instead of ZIP code if you're "
    + "outside the US, or want to skip the ZIP lookup.", numberField("events.latitude", {step: "0.0001"}));
  const lonRow = fieldRow("Longitude", "Decimal degrees (e.g. -89.8339). Paired with Latitude above.",
    numberField("events.longitude", {step: "0.0001"}));
  zipRow.style.display = hasLatLon ? "none" : "flex";
  latRow.style.display = hasLatLon ? "flex" : "none";
  lonRow.style.display = hasLatLon ? "flex" : "none";
  sec.appendChild(zipRow);
  sec.appendChild(latRow);
  sec.appendChild(lonRow);

  zipRadio.onchange = () => {
    if (!zipRadio.checked) return;
    zipRow.style.display = "flex"; latRow.style.display = "none"; lonRow.style.display = "none";
    cfgSet("events.latitude", null);
    cfgSet("events.longitude", null);
  };
  latRadio.onchange = () => {
    if (!latRadio.checked) return;
    zipRow.style.display = "none"; latRow.style.display = "flex"; lonRow.style.display = "flex";
    cfgSet("events.zip", null);
  };

  sec.appendChild(fieldRow("Poll interval (minutes)", "How often to check NWS alerts and Open-Meteo for "
    + "current weather conditions. Only relevant when Storm/snow/rain tagging above is on.",
    numberField("events.poll_minutes", {default: 5})));
  sec.appendChild(fieldRow("Burst interval (seconds)", "Capture interval used instead of the normal "
    + "Capture > Interval (seconds) while any tag below is active — pick a value that evenly divides the "
    + "normal interval so timing stays predictable, e.g. 10s bursts within a 60s normal interval.",
    numberField("events.burst_interval_seconds", {default: 10, min: 10})));
  sec.appendChild(fieldRow("Burst tags", "Which active tags switch capture to the faster Burst interval above "
    + "— e.g. capture more frequently during an actual storm so the event clip (see Event video clips below) "
    + "has enough footage.",
    tagCheckGroup("events.burst_tags", ["storm", "wind", "snow", "rain"]), true));

  // Shared limitation for both sliders below, stated once rather than in
  // each subsection: they only govern the Open-Meteo path. NWS alerts
  // (NWS_TAG_MAP) and NWS station observations (NWS_OBSERVED_MAP) are
  // keyword matches and stay unthresholded either way — a Thunderstorm or
  // Winter Storm Warning tags storm/snow no matter what's set below. That's
  // already true of the storm slider today; the snow slider is simply
  // consistent with it.
  const sensitivityHint = document.createElement("div");
  sensitivityHint.className = "cfg-hint-block";
  sensitivityHint.textContent = "The sliders below tune the Open-Meteo signal only. NWS alerts and station "
    + "observations are keyword matches, not thresholds — a Thunderstorm or Winter Storm Warning still tags "
    + "storm/snow no matter where these are set.";
  sec.appendChild(sensitivityHint);

  const capeRow = fieldRow("Convective energy (CAPE, J/kg)",
    "How much instability in the atmosphere counts as storm-like, when rain is ALSO falling. CAPE on its own "
    + "is only potential — it can sit above 2000 under a completely clear sky — so it never tags a storm by "
    + "itself. Around 800 is ordinary thunderstorm territory; 2500+ is a severe setup.",
    numberField("events.storm_cape_min", {default: 800, min: 0}));
  const precipRow = fieldRow("Minimum rainfall (mm)",
    "How much precipitation counts as \"actually raining\" for the check above. The default is deliberately "
    + "tiny — it exists to rule out a dry but unstable sky, not to measure how hard it's raining. It's a "
    + "presence test, not an intensity dial, which is why it only moves between tiers at Conservative below "
    + "— the other two tiers agree it just needs to be nonzero.",
    numberField("events.storm_precip_mm", {default: 0.1, min: 0, step: "0.1"}));
  const gustRow = fieldRow("Wind gusts (km/h)",
    "Gusts this strong tag `wind`, rain or no rain. Wind is its own event, separate from storms: windy days "
    + "make fun cloud timelapses. 60 km/h is roughly 37 mph. Pick `wind` under Burst tags and Event video "
    + "clips to record it.",
    numberField("events.wind_gust_kmh", {default: 60, min: 0}));

  const tuning = sensitivityGroup({
    title: "Storm detection tuning",
    intro: "Weather services report \"thunderstorm\" far less often than thunderstorms actually happen — a "
      + "storm downpour usually comes back labelled as rain showers. So a storm is also inferred from the "
      + "physical measurements below. Pick a tier, or edit the raw numbers directly for a custom setup.",
    presets: STORM_SENSITIVITY_PRESETS,
    describe: v => `CAPE ${v["events.storm_cape_min"]} J/kg · rain ${v["events.storm_precip_mm"]} mm`,
    rows: [
      {path: "events.storm_cape_min", row: capeRow},
      {path: "events.storm_precip_mm", row: precipRow},
    ],
  });
  tuning.appendChild(fieldRow("Outage grace (minutes)",
    "If a weather service stops responding — these free APIs hand out timeouts and 503s fairly regularly — "
    + "keep its last known tags for this long instead of treating the outage as \"all clear\". Without it, a "
    + "single failed check ends a storm burst early. Set 0 to disable. Not part of the tiers above — this is "
    + "an outage policy, not a sensitivity.",
    numberField("events.stale_grace_minutes", {default: 15, min: 0})));
  sec.appendChild(tuning);

  sec.appendChild(sensitivityGroup({
    title: "Wind detection tuning",
    intro: "Gusty days tag \"wind\", separately from storms. Windy days can make good cloud timelapses; pick "
      + "wind under Burst tags and Event video clips to record them.",
    presets: WIND_SENSITIVITY_PRESETS,
    describe: v => `gusts ${v["events.wind_gust_kmh"]} km/h`,
    rows: [
      {path: "events.wind_gust_kmh", row: gustRow},
    ],
  }));

  const snowRow = fieldRow("Minimum snowfall (cm)",
    "cm in the reporting interval before live snow tagging fires — deliberately the same \"in the reporting "
    + "interval\" phrasing as Minimum rainfall above, and NOT the same unit as the Forecast tab's Minimum "
    + "snow (cm) below, which accumulates across a whole day. At 0 (the default), any Open-Meteo snow code or "
    + "any measurable snowfall at all tags snow — the same behavior as today, plus catching measurable "
    + "snowfall reported with no snow code.",
    numberField("events.snow_cm_min", {default: 0.0, min: 0, step: "0.1"}));

  const snowGroup = sensitivityGroup({
    title: "Snow detection tuning",
    intro: "Same idea as storm detection above, for live snow tagging. Raise it to require an actual "
      + "snowfall rate instead of a bare snow code or trace amount.",
    presets: SNOW_SENSITIVITY_PRESETS,
    describe: v => `snow ${v["events.snow_cm_min"]} cm`,
    rows: [
      {path: "events.snow_cm_min", row: snowRow},
    ],
  });
  sec.appendChild(snowGroup);

  const fc = document.createElement("div");
  fc.className = "cfg-subsection";
  const fh = document.createElement("h4");
  fh.textContent = "Forecast tab";
  fc.appendChild(fh);
  const fintro = document.createElement("div");
  fintro.className = "cfg-hint-block";
  fintro.textContent = "The Forecast tab shows storms, wind, snow, and moon events coming up. It only reads "
    + "forecasts — it never changes what gets captured. The thresholds above decide what counts as a "
    + "forecast storm too, so what it predicts matches what actually gets tagged.";
  fc.appendChild(fintro);

  fc.appendChild(fieldRow("Days ahead",
    "How far ahead to look, up to 10. Open-Meteo forecasts 10 days out; the US National Weather "
    + "Service forecast used to double-check it only reaches about 7, so days 8-10 rest on a single "
    + "model — the tab marks those days rather than pretending they're as solid as tomorrow.",
    numberField("events.forecast_days", {default: 10, min: 1, max: 10})));
  fc.appendChild(fieldRow("Minimum snow (cm)",
    "How much snow has to be expected across a day before it's worth showing. A dusting that melts "
    + "on contact makes a dull timelapse; the default is roughly \"you can see it settling\".",
    numberField("events.forecast_snow_cm_min", {default: 0.5, min: 0, step: "0.1"})));
  sec.appendChild(fc);

  return sec;
}

function buildEventsVideoSection() {
  const sec = document.createElement("div");
  sec.className = "cfg-section";
  sec.innerHTML = `<h3>Event video clips</h3>`;
  sec.appendChild(fieldRow("Tags that get their own clip", "Each night, any contiguous span of frames sharing "
    + "one of these active tags gets rendered into its own short clip (separate from the daily/yearly videos) "
    + "— e.g. a dedicated video for each storm. Any tag works here, including moon phases and seasons, not "
    + "just weather.",
    tagCheckGroup("events_video.tags", EVENT_TAGS), true));
  // (events_video.min_frames -> min_seconds is migrated once at load: M.migrateConfig.)
  sec.appendChild(fieldRow("Minimum clip length (seconds)",
    "Every tagged span still gets a clip, even a brief one (e.g. a storm alert that clears in a couple of "
    + "minutes) — but a clip shorter than this gets padded out with extra frames from before/after the event "
    + "so it's never just a blink-and-you-miss-it couple of frames. Converted to a frame count using Frame "
    + "rate (fps) below.",
    numberField("events_video.min_seconds", {default: 5, min: 0, step: "0.5"})));
  sec.appendChild(fieldRow("Merge gap (minutes)",
    "Two spans of the same tag separated by less than this are rendered as one clip instead of two — a "
    + "storm that briefly drops below threshold and comes right back still gets a single continuous video. "
    + "The same gap also decides which frames are held out of the daily video when Daily video > Include "
    + "event frames is off, so the two always agree on where one event ends and the next begins. Per-tag "
    + "overrides aren't editable in this UI — set events_video.gap_minutes_by_tag directly in config.yaml "
    + "(a hand-set value there survives a save from this page untouched).",
    numberField("events_video.gap_minutes", {default: 20, min: 0})));
  sec.appendChild(fieldRow("Frame rate (fps)", "Playback speed of event clips, in frames per second — same "
    + "idea as Daily video's Frame rate.", numberField("events_video.fps", {default: 30})));
  sec.appendChild(fieldRow("Quality (CRF)", "x264 quality for event clips — same scale as Daily video's "
    + "Quality (CRF): lower is higher quality and bigger file, higher is more compressed and smaller.",
    numberField("events_video.crf", {default: 20})));
  sec.appendChild(fieldRow("Encode preset", "x264 encode speed vs. compression for event clips — same "
    + "tradeoff as Daily video's Encode preset.",
    selectField("events_video.preset", X264_PRESETS, {default: "medium"})));
  sec.appendChild(fieldRow("Deflicker window",
    "Frames averaged to smooth exposure flicker in event clips. Defaults to 0 (off) here specifically because "
    + "deflickering would smooth away lightning flashes in storm clips — turning it on for a tag without that "
    + "concern (e.g. snow) can look better. Per-tag overrides aren't editable in this UI — set "
    + "events_video.deflicker_by_tag directly in config.yaml.",
    numberField("events_video.deflicker_size", {default: 0})));
  sec.appendChild(fieldRow("Retention (days)", "Deletes an event clip this many days after the date in its "
    + "filename. 0 keeps every event clip forever.",
    numberField("events_video.retention_days", {default: 0})));
  return sec;
}

function buildWebappSection() {
  const sec = document.createElement("div");
  sec.className = "cfg-section";
  sec.innerHTML = `<h3>Web UI</h3>`;
  const lim = key => (state.webappLimits || {})[key] || {};
  const range = key => {
    const l = lim(key);
    return l.min != null && l.max != null ? `${l.min}\u2013${l.max}` : "";
  };
  const restartNote = "**Needs a web restart**";

  const server = document.createElement("div");
  server.className = "cfg-subsection";
  server.innerHTML = `<h4>Server</h4>`;
  server.appendChild(fieldRow("Host", "Network interface this web UI listens on. 0.0.0.0 listens on every "
    + "interface, making it reachable from other devices on your network — use 127.0.0.1 to restrict it to "
    + "this machine only. Takes effect on restart (see Restart services below).",
    textField("webapp.host", {default: "0.0.0.0"})));
  server.appendChild(fieldRow("Port", "TCP port this web UI listens on. Takes effect on restart (see Restart "
    + "services below).", numberField("webapp.port", {default: 8080})));
  server.appendChild(fieldRow("Workers", `Gunicorn worker processes (${range("workers")}). ${restartNote}: `
    + "use Restart services below on a systemd install, or restart the web container on Docker.",
    intField("webapp.workers", lim("workers"))));
  server.appendChild(fieldRow("Threads per worker", `Requests each worker handles at once `
    + `(${range("threads")}). ${restartNote} (see Workers).`,
    intField("webapp.threads", lim("threads"))));
  sec.appendChild(server);

  const signin = document.createElement("div");
  signin.className = "cfg-subsection";
  signin.innerHTML = `<h4>Sign-in</h4>
    <div class="cfg-hint-block">Only used when a Config passcode is set.</div>`;
  signin.appendChild(fieldRow("Session length (hours)", `How long a sign-in lasts, in hours `
    + `(${range("session_hours")}). Applies to new sign-ins; existing ones keep the length they started with.`,
    intField("webapp.session_hours", lim("session_hours"))));
  signin.appendChild(fieldRow("Failed sign-ins before lockout", `Wrong passcodes allowed within the window `
    + `before sign-in locks (${range("login_max_failures")}). Applies as soon as you save. `
    + "The lockout can't be turned off.",
    intField("webapp.login_max_failures", lim("login_max_failures"))));
  signin.appendChild(fieldRow("Lockout window (seconds)", `How far back failed sign-ins are counted, in `
    + `seconds (${range("login_window_seconds")}). Applies as soon as you save.`,
    intField("webapp.login_window_seconds", lim("login_window_seconds"))));
  const summary = document.createElement("div");
  summary.className = "cfg-hint-block cfg-gap";
  const fmtSeconds = n => {
    if (n % 3600 === 0) return `${n / 3600} ${n === 3600 ? "hour" : "hours"}`;
    if (n % 60 === 0) return `${n / 60} ${n === 60 ? "minute" : "minutes"}`;
    return `${n} ${n === 1 ? "second" : "seconds"}`;
  };
  const updateSummary = () => {
    const max = cfgGet("webapp.login_max_failures", lim("login_max_failures").default);
    const win = cfgGet("webapp.login_window_seconds", lim("login_window_seconds").default);
    summary.replaceChildren();
    if (Number.isInteger(max) && Number.isInteger(win) && max > 0 && win > 0) {
      summary.append("Sign-in locks after ", h("strong", {text: String(max)}),
        ` wrong ${max === 1 ? "passcode" : "passcodes"} within `,
        h("strong", {text: fmtSeconds(win)}), ".");
    }
  };
  signin.addEventListener("input", updateSummary);
  updateSummary();
  signin.appendChild(summary);
  sec.appendChild(signin);

  const colorRow = document.createElement("div");
  colorRow.className = "cfg-row cfg-row-col";
  const colorLabel = document.createElement("div");
  colorLabel.className = "cfg-label";
  colorLabel.textContent = "Accent color";
  const swatchGroup = document.createElement("div");
  swatchGroup.className = "swatch-radio";
  const current = cfgGet("webapp.accent_color", M.DEFAULT_ACCENT);
  state.accentColors.forEach(name => {
    const label = document.createElement("label");
    const radio = document.createElement("input");
    radio.type = "radio"; radio.name = "accent"; radio.value = name;
    radio.checked = name === current;
    radio.onchange = () => cfgSet("webapp.accent_color", name);
    const dot = document.createElement("span");
    dot.className = "swatch-dot";
    dot.style.background = M.ACCENT_HEX[name] || "#888";   // CSSOM, allowed by the CSP
    label.appendChild(radio);
    label.appendChild(dot);
    label.appendChild(document.createTextNode(name));
    swatchGroup.appendChild(label);
  });
  colorRow.appendChild(colorLabel);
  colorRow.appendChild(swatchGroup);
  sec.appendChild(colorRow);

  const hint = document.createElement("div");
  hint.className = "cfg-hint-block cfg-gap";
  hint.textContent = "Accent color applies on next page load after saving. Sign-in settings apply as soon "
    + "as you save (session length, to new sign-ins). Host, port, workers and threads need a web restart.";
  sec.appendChild(hint);

  return sec;
}

function buildMqttSection() {
  const sec = document.createElement("div");
  sec.className = "cfg-section";
  sec.innerHTML = `<h3>Home Assistant (MQTT)</h3>
    <div class="cfg-hint-block">MQTT settings take effect after capture restarts. The Restart
    button restarts capture and web on systemd installs; on Docker, restart the
    <code>capture</code> container.</div>`;
  sec.appendChild(fieldRow("Publish to Home Assistant", "Publishes camera, burst, build, disk and "
    + "update status to an MQTT broker using Home Assistant discovery. Read-only: Home Assistant can't "
    + "control ReoLapse. Publishing runs in the capture service, so changes apply after capture restarts.",
    checkboxField("mqtt.enabled", {default: false})));
  sec.appendChild(fieldRow("Broker host", "Hostname or IP of the MQTT broker, e.g. your Home Assistant "
    + "machine's IP for the Mosquitto add-on. Not `core-mosquitto`: that name only works "
    + "inside Home Assistant.", textField("mqtt.host", {default: "", placeholder: "192.168.1.20"})));
  sec.appendChild(fieldRow("Broker port", "1883 is the usual plain port, 8883 for TLS.",
    numberField("mqtt.port", {default: 1883, min: 1, max: 65535})));
  sec.appendChild(fieldRow("Username", "Leave blank if the broker needs no login.",
    textField("mqtt.username", {default: ""})));
  sec.appendChild(fieldRow("Password", "Never stored here: pick the `.env` variable that holds "
    + "it (e.g. `MQTT_PASSWORD`). Home Assistant's Mosquitto add-on needs one: it logs "
    + "clients in as a Home Assistant user.",
    passwordField("mqtt.password", {vars: state.mqttPasswordVars, placeholder: "MQTT_PASSWORD",
                                    allowNone: true}), true));
  sec.appendChild(fieldRow("Use TLS", "Encrypt the connection and verify the broker's certificate. "
    + "There is deliberately no option to skip verification.",
    checkboxField("mqtt.tls", {default: false})));
  sec.appendChild(fieldRow("CA certificate path", "Only for a broker with a self-signed certificate: the path "
    + "to its CA file on this machine. Blank uses the system's CAs.",
    textField("mqtt.tls_ca", {default: ""})));
  sec.appendChild(fieldRow("Node ID", "Namespace for topics and entity ids (a-z, 0-9, _ and -). Change it "
    + "only to run a second ReoLapse instance against the same broker.",
    textField("mqtt.node_id", {default: "reolapse"})));
  sec.appendChild(fieldRow("Discovery prefix", "Must match Home Assistant's MQTT discovery prefix "
    + "(almost always `homeassistant`).",
    textField("mqtt.discovery_prefix", {default: "homeassistant"})));
  sec.appendChild(fieldRow("Web UI address", "How Home Assistant reaches this web UI, e.g. "
    + "http://192.168.1.20:8080. Enables the latest-frame images and the video links in events.",
    textField("mqtt.base_url", {default: "", placeholder: "http://192.168.1.20:8080"})));
  sec.appendChild(fieldRow("Publish interval (seconds)", "How often state is checked and changes published. "
    + "Minimum 10.", numberField("mqtt.publish_interval_seconds", {default: 30, min: 10})));
  return sec;
}

// Poll for video-build activity and show a header indicator while a build runs.
let _lastBuildState = null;
let _lastBuild = null;   // the `last` record from /api/build-status (kind, label, finished_at, seconds, ok)

// The failed-build indicator is clickable: it says what failed and when, where
// to look, and (for the two kinds a rebuild button exists for) offers to retry.
// Native confirm/alert for now; a later phase turns this into a dialog.
async function showBuildFailure() {
  const last = _lastBuild;
  if (!last || last.ok !== false) return;
  const kind = last.kind || "build";
  const facts = [
    `Kind: ${kind}`,
    last.label ? `${kind === "yearly" ? "Year" : "Date"}: ${last.label}` : null,
    last.finished_at ? `Finished: ${last.finished_at}` : null,
    last.seconds != null ? `Ran for: ${fmtDuration(last.seconds)}` : null,
  ].filter(Boolean).join("\n");
  const logs = "Check the service logs for the reason: journalctl -u reolapse-web";
  const rebuildable = (kind === "daily" || kind === "yearly") && last.label;
  if (!rebuildable) {
    alert(`The last ${kind} build failed.\n\n${facts}\n\n${logs}`);
    return;
  }
  if (confirm(`The last ${kind} build failed.\n\n${facts}\n\n${logs}\n\n`
              + `Rebuild ${last.label} now (all cameras)?`)) {
    await startBuild(last.label, "", null, kind);
  }
}
(function wireBuildIndicator() {
  const el = document.getElementById("build-indicator");
  el.addEventListener("click", () => {
    if (el.classList.contains("build-failed")) showBuildFailure();
  });
  el.addEventListener("keydown", e => {
    if ((e.key === "Enter" || e.key === " ") && el.classList.contains("build-failed")) {
      e.preventDefault();
      showBuildFailure();
    }
  });
}());
async function pollBuildStatus() {
  const el = document.getElementById("build-indicator");
  if (!el) return;
  try {
    const s = await (await fetch("/api/build-status")).json();
    const running = s.state === "running";
    const last = s.last || {};
    _lastBuild = s.last || null;
    const failed = !running && last.ok === false;
    el.classList.toggle("build-failed", failed);
    // Keyboard users get the same details the click opens.
    if (failed) { el.setAttribute("role", "button"); el.tabIndex = 0; }
    else { el.removeAttribute("role"); el.removeAttribute("tabindex"); }
    if (running) {
      // Built from text nodes rather than innerHTML: the detail carries camera
      // names straight out of config.yaml.
      const kind = s.kind ? s.kind + " " : "";
      el.textContent = "";
      const spin = document.createElement("span");
      spin.className = "build-spin";
      el.appendChild(spin);
      el.append(` Building ${kind}videos`);
      if (s.detail) el.append(` — ${s.detail}`);
      el.append("…");
      el.title = el.textContent.trim();   // full text when the header truncates
      el.hidden = false;
    } else if (last.ok === false) {
      // A failed build used to render nothing at all -- the indicator simply
      // hid itself -- so builds could stay broken for days with no sign of it
      // anywhere in the UI.
      const label = last.label ? ` (${last.label})` : "";
      el.textContent = `Last ${last.kind || "build"} build failed${label}`;
      el.title = "Click for details and to rebuild";
      el.hidden = false;
    } else {
      el.hidden = true;
    }
    // A build just finished — refresh the video list so the new one shows up
    // (skip while the user is on the Config page to avoid interrupting edits).
    if (_lastBuildState === "running" && !running && state.type !== "config") {
      load();
    }
    _lastBuildState = s.state;
  } catch (e) { /* transient; try again next tick */ }
}
setInterval(pollBuildStatus, 8000);

load();
pollBuildStatus();
