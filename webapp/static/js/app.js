// Pure logic (config get/set, dirty diff, presets, accent map, label parsing)
// lives in model.js so `node --test` can exercise it; this file is the DOM.
const M = window.ReoModel;

let state = { videos: [], cameras: [], type: "home", cfgConfirmSeq: 0,
              before: "home",
              videosLoaded: false, autoplay: false,
              configSection: M.DEFAULT_SECTION, configCameraIndex: 0,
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

// --- Dialogs, toasts, fold motion (RL-21 Phase 3) -----------------------------
// Everything below builds text with textContent / elements only: dialog and toast
// text carries camera names, labels and server errors.

const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

// A dialog or toast body: a string, a node, or an array of either (each string
// becomes a paragraph; `code` spans are written as backticks, see richText).
function bodyNodes(body) {
  return [].concat(body == null ? [] : body).map(part =>
    typeof part === "string" ? richText(h("p"), part) : part);
}

// Native <dialog>, one at a time. Resolves true on the confirm button, false on
// Cancel, Escape or a click on the backdrop. It opens growing from `trigger` (the
// element that opened it, by default the focused one), closes quickly, and puts
// focus back on the trigger. `cancelLabel: null` makes it a notice (one button).
let _dialogOpen = null;
let _dialogGen = 0;   // which call owns the shared <dialog> right now
function confirmDialog(opts) {
  if (_dialogOpen) _dialogOpen(false);
  const gen = ++_dialogGen;
  const dlg = document.getElementById("dialog");
  const trigger = opts.trigger || (document.activeElement !== document.body ? document.activeElement : null);
  const ok = document.getElementById("dialog-ok");
  const cancel = document.getElementById("dialog-cancel");
  document.getElementById("dialog-title").textContent = opts.title;
  document.getElementById("dialog-body").replaceChildren(...bodyNodes(opts.body));
  ok.textContent = opts.confirmLabel || "OK";
  ok.classList.toggle("is-danger", !!opts.danger);
  cancel.textContent = opts.cancelLabel || "Cancel";
  cancel.hidden = opts.cancelLabel === null;

  return new Promise(resolve => {
    let settled = false;
    const finish = answer => {
      if (settled) return;
      settled = true;
      _dialogOpen = null;
      ok.onclick = cancel.onclick = dlg.onclick = dlg.oncancel = null;
      const done = () => {
        // A newer call may already own the dialog (it replaced this one while
        // it was closing): then leave the dialog and focus alone.
        if (gen === _dialogGen) {
          dlg.classList.remove("is-closing");
          if (dlg.open) dlg.close();
          if (trigger && trigger.isConnected) trigger.focus();
        }
        resolve(answer);
      };
      if (reducedMotion()) { done(); return; }
      dlg.classList.add("is-closing");
      setTimeout(done, 120);
    };
    _dialogOpen = finish;
    ok.onclick = () => finish(true);
    cancel.onclick = () => finish(false);
    dlg.oncancel = e => { e.preventDefault(); finish(false); };       // Escape
    dlg.onclick = e => {                                                // the backdrop
      const r = dlg.getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) finish(false);
    };
    dlg.classList.remove("is-closing");
    if (!dlg.open) dlg.showModal();
    // Grow from the trigger: transform-origin is relative to the dialog's own box.
    if (trigger && trigger.getBoundingClientRect) {
      const t = trigger.getBoundingClientRect(), d = dlg.getBoundingClientRect();
      dlg.style.transformOrigin = `${t.left + t.width / 2 - d.left}px ${t.top + t.height / 2 - d.top}px`;
    }
    (opts.danger ? cancel : ok).focus();
  });
}

// One stack, bottom-right. kind: "success" | "info" | "warning" | "error".
// Errors stay until closed; the rest leave after 5 s (M.toastPlan).
function toast(kind, text, opts) {
  const plan = M.toastPlan(kind);
  const close = h("button", {type: "button", class: "delete is-small", "aria-label": "Dismiss"});
  const el = h("div", {class: `toast is-${kind}`, role: plan.role},
    h("div", {class: "toast-text"},
      opts && opts.title ? h("strong", {text: opts.title}) : null,
      ...bodyNodes(text)),
    close);
  const remove = () => {
    if (!el.isConnected) return;
    if (reducedMotion()) { el.remove(); return; }
    el.classList.add("is-leaving");
    setTimeout(() => el.remove(), 120);
  };
  close.onclick = remove;
  document.getElementById("toasts").append(el);
  if (plan.autoDismissMs) setTimeout(remove, plan.autoDismissMs);
  return el;
}

// <details> folds ease their height open (180 ms) and snap shut. The click's
// default action opens the fold after this handler runs, so measure on the next frame.
document.addEventListener("click", e => {
  const summary = e.target.closest && e.target.closest("details > summary");
  if (!summary || reducedMotion()) return;
  const det = summary.parentElement;
  if (det.open) return;
  const from = det.getBoundingClientRect().height;
  requestAnimationFrame(() => {
    if (!det.open) return;
    const to = det.getBoundingClientRect().height;
    if (to <= from) return;
    det.animate([{height: from + "px", overflow: "hidden"}, {height: to + "px", overflow: "hidden"}],
                {duration: 180, easing: "ease-out"});
  });
});

async function load() {
  const res = await fetch("/api/videos");
  const data = await res.json();
  state.videos = data.videos;
  state.videosLoaded = true;
  state.autoplay = data.autoplay === true;   // RL-31: re-read on every load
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
  checkWhatsNew();

  state.cameras = data.cameras || [];
  // Home draws before this list arrives (and again each time a build finishes):
  // update its video-driven panels in place instead of rebuilding the page.
  if (state.type === "home" && homeMounted()) homeVideosChanged();
  else refresh({keep: true});   // a refresh must not restart the video being watched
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

// Keeps the header consistent with state.type: the one current view carries
// aria-current.
function syncNav() {
  document.querySelectorAll("#types a").forEach(a => {
    if (a.dataset.type === state.type) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
}

// The main nav: plain links built from M.NAV_ITEMS (Home, Videos, Forecast, Storage,
// Capture health, Config).
function buildNav() {
  document.getElementById("types").replaceChildren(...M.NAV_ITEMS.map(item =>
    h("a", {href: "#", "data-type": item.type, text: item.label})));
}

// Unsaved Config edits live only in state.configData. Anything that would
// replace that page (the nav, a re-fetch of the config) asks first.
function configDirty() {
  return state.type === "config" && M.isDirty(state.cfgSnapshot, state.configData);
}
// Asks first (a dialog), so callers await it.
async function confirmDiscardConfig(what, trigger) {
  if (!configDirty()) return true;
  return confirmDialog({
    title: "Unsaved changes",
    body: `You have unsaved Config changes. ${what} and discard them?`,
    confirmLabel: "Discard changes", cancelLabel: "Keep editing", danger: true, trigger,
  });
}

// The URL records which Config section is open (#config/capture) or the Videos
// view's filters and open video (#videos?type=daily&camera=x&v=x/daily/2026-11-08),
// so Back and links work. Every in-page navigation goes through refresh(), which
// keeps the hash in step; a hash typed or followed by the user comes back through
// the hashchange listener below. opts.replace rewrites the current entry instead of
// adding one (the player opening, stepping and closing never fill the history).
function syncHash(opts) {
  const write = url => {
    if (opts && opts.replace) history.replaceState(null, "", url);
    else history.pushState(null, "", url);
  };
  const inConfigHash = M.sectionFromHash(location.hash) != null;
  if (state.type === "config") {
    if (location.hash !== M.hashForSection(state.configSection)) {
      const url = M.hashForSection(state.configSection);
      if (inConfigHash) history.replaceState(null, "", url);   // e.g. #config/typo
      else history.pushState(null, "", url);
    }
  } else if (state.type === "videos") {
    const url = M.videosHash(G.filters, G.player && G.player.key);
    if (location.hash !== url) write(url);
  } else if (inConfigHash || M.parseVideosHash(location.hash)) {
    history.pushState(null, "", location.pathname + location.search);
  }
}

window.addEventListener("hashchange", async () => {
  // The retired #daily / #yearly / #events hashes still work as links.
  const legacy = M.legacyVideosHash(location.hash);
  if (legacy) history.replaceState(null, "", legacy);
  const videosHash = M.parseVideosHash(location.hash);
  if (videosHash) { applyVideosHash(videosHash); return; }
  const section = M.sectionFromHash(location.hash);
  if (section) {
    state.configSection = section;
    // #config and #config/typo are rewritten to the section they opened.
    if (location.hash !== M.hashForSection(section)) history.replaceState(null, "", M.hashForSection(section));
    if (state.type !== "config") {
      state.before = state.type;
      state.type = "config";
      syncNav();
      refresh();
    } else if (document.getElementById("cfg-section-body")) {
      showConfigSection(section);   // the form is up: switch sections, keep every edit
    }
    return;
  }
  // Back past the Config entry, or the hash was cleared.
  if (state.type === "videos") {
    state.type = "home";
    syncNav();
    refresh();
    return;
  }
  if (state.type === "config") {
    if (!await confirmDiscardConfig("Leave Config")) {
      history.pushState(null, "", M.hashForSection(state.configSection));
      return;
    }
    state.type = state.before || "home";
    syncNav();
    refresh();
  }
});

function refresh(opts) {
  syncHash();
  const sidebar = document.getElementById("sidebar");
  if (state.type !== "config") {
    document.getElementById("cfg-footer").classList.remove("visible");
    state.cfgSnapshot = null;   // no Config page, no unsaved edits to guard
  }
  // The sidebar holds the section menu on Config only (renderConfigForm unhides it
  // once the form exists); elsewhere it would be an empty 260px column.
  sidebar.hidden = true;
  sidebar.classList.toggle("is-config", state.type === "config");
  document.getElementById("player-area").classList.toggle("is-gallery", M.isVideoView(state.type));
  if (!M.isVideoView(state.type)) closePlayer({fromHash: true});
  if (state.type === "home") renderHome();
  else if (state.type === "storage") renderStorage();
  else if (state.type === "cameras") renderAvailability();
  else if (state.type === "forecast") renderForecast();
  else if (state.type === "config") renderConfig();
  else renderVideos(opts);
}

document.getElementById("types").addEventListener("click", async e => {
  const link = e.target.closest("a[data-type]");
  if (!link) return;
  e.preventDefault();
  const type = link.dataset.type;
  if (!await confirmDiscardConfig(type === "config" ? "Reload Config" : "Leave Config", link)) return;
  if (type === "config" && state.type !== "config") state.before = state.type;
  state.type = type;
  syncNav();
  refresh();
});

async function goHome() {
  if (!await confirmDiscardConfig("Leave Config")) return;
  state.type = "home";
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
  const attention = data.attention;
  const heavy = M.heavyDayWarning(s, attention);

  let tier = null, msg = null, severity = "";
  if (freePct <= 0 || M.diskFull(s, attention)) {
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
    const days = Math.max(1, Math.round(runway));
    msg = `Storage runs out in about ${days} ${days === 1 ? "day" : "days"} at the current growth rate.`;
  } else if (heavy) {
    tier = "heavy";
    severity = "warning-severe";
    msg = heavy.text;
  }
  if (!tier) return;

  // The disk figures are read live (disk_live). Only an answer without them is
  // a stats file as the last build wrote it, which a run of failed builds leaves
  // days old -- say so rather than quoting stale free space as if it were current.
  let staleNote = "";
  const gen = data.generated_at ? Date.parse(data.generated_at.replace(" ", "T")) : NaN;
  if (!s.disk_live && !isNaN(gen) && Date.now() - gen > 36 * 3600 * 1000) {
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

// RL-59: "Updated to X -- see what's new". The server says whether this start
// followed an upgrade; the browser remembers which version it was dismissed for.
// Every CHANGELOG string goes through textContent (M.inlineParts splits the
// **bold** and `code` runs); nothing here uses innerHTML.
async function checkWhatsNew() {
  const warnBox = document.getElementById("warnings");
  warnBox.querySelectorAll(".whatsnew-banner").forEach(el => el.remove());
  let data;
  try { data = await (await fetch("/api/whats-new")).json(); }
  catch (e) { return; }   // best-effort
  let seen = null;
  try { seen = localStorage.getItem(M.WHATS_NEW_SEEN_KEY); } catch (e) {}
  if (!M.shouldShowWhatsNew(data, seen)) return;

  const div = document.createElement("div");
  div.className = "warning whatsnew-banner";
  const text = document.createElement("span");
  text.className = "warn-text";
  text.append(M.whatsNewHeadline(data) + " — ");
  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "whatsnew-toggle";
  toggle.setAttribute("aria-expanded", "false");
  toggle.textContent = "Show";
  text.appendChild(toggle);
  div.appendChild(text);

  const body = document.createElement("div");
  body.className = "whatsnew-body";
  body.hidden = true;
  (data.sections || []).forEach(sec => {
    const title = document.createElement("div");
    title.className = "whatsnew-title";
    title.textContent = sec.title;
    body.appendChild(title);
    const list = document.createElement("ul");
    (sec.items || []).forEach(item => {
      const li = document.createElement("li");
      M.inlineParts(item).forEach(part => {
        if (part.kind === "text") { li.append(part.text); return; }
        if (part.kind === "link") {
          const a = document.createElement("a");
          a.href = part.href;          // limited to this project's GitHub by M.inlineParts
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.textContent = part.text;
          li.appendChild(a);
          return;
        }
        const el = document.createElement(part.kind === "code" ? "code" : "strong");
        el.textContent = part.text;
        li.appendChild(el);
      });
      list.appendChild(li);
    });
    body.appendChild(list);
  });
  if (data.changelog_url) {
    const link = document.createElement("a");
    link.href = data.changelog_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = "Full changelog";
    body.appendChild(link);
  }
  toggle.addEventListener("click", () => {
    body.hidden = !body.hidden;
    toggle.textContent = body.hidden ? "Show" : "Hide";
    toggle.setAttribute("aria-expanded", body.hidden ? "false" : "true");
  });

  div.classList.add("warning-dismissable");
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "warn-dismiss";
  btn.setAttribute("aria-label", "Dismiss");
  btn.textContent = "×";
  btn.addEventListener("click", () => {
    try { localStorage.setItem(M.WHATS_NEW_SEEN_KEY, String(data.version)); } catch (e) {}
    div.remove();
  });
  div.appendChild(btn);
  div.appendChild(body);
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

const MONTH_NAMES = M.MONTH_NAMES;

// --- Videos gallery (RL-25) ----------------------------------------------------
// One view replaces Daily / Yearly / Events. The server pages and filters
// (GET /api/videos?type=&camera=&tag=&when=&page=&per=), the URL hash carries the
// filters and the open video, and a card click opens the player dialog. Every
// string from the server (camera names, labels, tags, reasons) goes through h()
// or textContent; the only dynamic styles are set through the CSSOM.
const G = {
  filters: Object.assign({}, M.DEFAULT_VIDEO_FILTERS),
  data: null,          // the last paged answer
  gen: 0,              // the newest request wins
  want: null,          // {key: {camera, type, label}, play} to open once the page is up
  player: null,        // {key} while the player is open
};

// The player's own moving parts; PLAYER.gen invalidates a stale fetch or frame loop.
const PLAYER = {gen: 0, raf: 0, times: null, item: null, trigger: null, busy: false, pushed: null};

const TYPE_NAMES = {daily: "Daily", yearly: "Yearly", events: "Event"};

function typeChip(item) {
  const tag = item.type === "events" ? item.tag : null;
  const name = tag ? M.tagIconName(tag) : null;
  return h("span", {class: "type-chip vc-chip"}, name ? icon(name) : null,
    h("span", {text: tag ? M.tagTitle(tag) : TYPE_NAMES[item.type] || item.type}));
}

function sameVideo(a, b) {
  return !!a && !!b && a.camera === b.camera && a.type === b.type && a.label === b.label;
}

// A CSS url() for a path that came from a file name: quote-safe.
function cssUrl(path) {
  return `url("${encodeURI(path).replace(/[()'"\\]/g, c => "%" + c.charCodeAt(0).toString(16))}")`;
}

function makeVideoCard(item) {
  const poster = h("span", {class: "vc-poster" + (item.poster ? "" : " is-empty")});
  if (item.poster) {
    poster.append(h("img", {src: item.poster, alt: "", loading: "lazy", decoding: "async"}));
  } else {
    poster.append(icon("camera"));
  }
  const sprite = h("span", {class: "vc-sprite", "aria-hidden": "true"});
  poster.append(sprite, typeChip(item),
    item.duration_s != null ? h("span", {class: "vc-dur mono", text: M.lengthLabel(item.duration_s)}) : null);

  // Hover scrub: pointer devices only; the pointer's position across the card picks
  // one of the sprite's 12 frames. Touch never scrubs, and the poster comes back
  // when the pointer leaves.
  if (item.sprite) {
    poster.addEventListener("pointermove", e => {
      if (e.pointerType === "touch") return;
      const r = poster.getBoundingClientRect();
      if (!r.width) return;
      if (!sprite.dataset.ready) {
        sprite.dataset.ready = "1";
        sprite.style.backgroundImage = cssUrl(item.sprite);
      }
      const frame = M.spriteFrame((e.clientX - r.left) / r.width, M.SPRITE_FRAMES);
      sprite.style.backgroundPosition = `${M.spritePosition(frame, M.SPRITE_FRAMES)}% 0`;
      sprite.classList.add("is-on");
    });
    poster.addEventListener("pointerleave", () => sprite.classList.remove("is-on"));
  }

  const tagLine = M.cardTagLine(item);
  const card = h("button", {type: "button", class: "vcard",
                            title: `${item.label}.mp4`,
                            "aria-label": `${item.camera} ${M.cardDate(item)}${tagLine ? ", " + tagLine : ""}`},
    poster,
    h("span", {class: "vc-body"},
      h("span", {class: "vc-row"},
        h("span", {class: "vc-date", text: M.cardDate(item)}),
        h("span", {class: "vc-size", text: `${item.size_mb} MB`})),
      h("span", {class: "vc-cam mono", text: item.camera}),
      tagLine ? h("span", {class: "vc-tag", text: tagLine}) : null));
  card.onclick = () => openPlayer(item, {trigger: card, play: true});
  return card;
}

// "2026 so far" with a neutral progress bar, "340 of 365 days" (days that have an
// archived frame). Past years read "2025" and "of 365 days".
function makeYearlyCard(item) {
  const card = makeVideoCard(item);
  const days = M.yearDays(item.label, new Date());
  const got = Math.min(item.days_archived || 0, days.through);
  const body = card.querySelector(".vc-body");
  const bar = h("span", {class: "vc-progress", role: "img",
                         "aria-label": `${got} of ${days.through} days archived`},
    h("span", {class: "vc-progress-fill"}));
  bar.firstChild.style.width = days.through ? `${Math.round(100 * got / days.through)}%` : "0%";
  const dateEl = body.querySelector(".vc-date");
  dateEl.textContent = days.partial && Number(item.label) === new Date().getFullYear()
    ? `${item.label} so far` : String(item.label);
  body.append(bar, h("span", {class: "vc-tag", text: `${got} of ${days.through} days`}));
  return card;
}

// A build that failed and left no video: a card in its month, with the way back
// into the failure dialog (and its Rebuild).
function makeFailedCard(c) {
  const card = h("button", {type: "button", class: "vcard is-failed",
                            "aria-label": `${c.camera} ${M.cardDate({type: c.type, label: c.label, date: c.date})}, no video, build failed`},
    h("span", {class: "vc-poster is-empty"},
      h("span", {class: "vc-fail-text", text: "No video \u00b7 Build failed"})),
    h("span", {class: "vc-body"},
      h("span", {class: "vc-row"},
        h("span", {class: "vc-date", text: M.cardDate({type: c.type, label: c.label, date: c.date})}),
        h("span", {class: "type-chip is-danger", text: "Failed"})),
      h("span", {class: "vc-cam mono", text: c.camera}),
      c.reason ? h("span", {class: "vc-tag", text: c.reason}) : null));
  card.onclick = () => showBuildFailure({
    kind: c.kind, label: c.label, camera: c.camera, ok: false,
    reason: c.reason, finished_at: c.finished_at}, {trigger: card, dated: true});
  return card;
}

function gallerySkeleton() {
  const cards = [];
  for (let i = 0; i < 8; i++) {
    cards.push(h("div", {class: "vcard is-skeleton", "aria-hidden": "true"},
      skel("skel-frame"), skel("skel-line"), skel("skel-line")));
  }
  return h("div", {class: "gallery", "aria-busy": "true"},
    h("div", {class: "vg-grid"}, ...cards));
}

// setFilters: a change of filter goes in the history (Back undoes it) and
// returns to page 1 unless the change is the page itself.
function setFilters(patch) {
  G.filters = Object.assign({}, G.filters, {page: 1}, patch);
  syncHash();
  renderVideos();
}

function selectOf(label, options, value, onChange) {
  const sel = h("select", {"aria-label": label});
  options.forEach(group => {
    const parent = group.label ? h("optgroup", {label: group.label}) : sel;
    group.options.forEach(o => parent.append(h("option", {value: o.value, text: o.label})));
    if (group.label) sel.append(parent);
  });
  sel.value = value;
  if (sel.value !== value) sel.selectedIndex = 0;
  sel.onchange = () => onChange(sel.value);
  return selectWrap(sel, "vf-select");
}

function filterBar(data) {
  const f = G.filters;
  const seg = h("div", {class: "buttons has-addons vf-seg", role: "group", "aria-label": "Video type"},
    ...M.VIDEO_TYPE_FILTERS.map(t => {
      const b = h("button", {type: "button", class: "button is-small vf-type" + (f.type === t ? " is-selected" : ""),
                             "aria-pressed": f.type === t ? "true" : "false",
                             text: t === "all" ? "All" : t[0].toUpperCase() + t.slice(1)});
      b.onclick = () => { if (f.type !== t) setFilters({type: t, tag: t === "events" || t === "all" ? f.tag : ""}); };
      return b;
    }));
  const cams = data.facets.cameras;
  const camSel = selectOf("Camera", [{options: [{value: "", label: "All cameras"}]
      .concat((cams.includes(f.camera) || !f.camera ? cams : cams.concat(f.camera))
        .map(c => ({value: c, label: c})))}], f.camera, v => setFilters({camera: v}));
  const tags = data.facets.tags;
  const tagSel = selectOf("Tag", [{options: [{value: "", label: "All tags"}]
      .concat((tags.includes(f.tag) || !f.tag ? tags : tags.concat(f.tag))
        .map(t => ({value: t, label: M.tagTitle(t)})))}], f.tag, v => setFilters({tag: v}));
  const whenSel = selectOf("When", M.whenOptions(data.facets, f.when), f.when, v => setFilters({when: v}));
  const dirty = f.type !== "all" || f.camera || f.tag || f.when !== "newest";
  const reset = dirty ? h("button", {type: "button", class: "button is-small is-text", text: "Reset"}) : null;
  if (reset) reset.onclick = () => setFilters({type: "all", camera: "", tag: "", when: "newest"});
  return h("div", {class: "vf-bar"}, seg, camSel, tagSel, whenSel, reset);
}

function pager(data) {
  const per = selectOf("Videos per page", [{options: M.VIDEO_PAGE_SIZES.map(n => ({value: String(n), label: String(n)}))}],
    String(data.per), v => setFilters({per: Number(v)}));
  const go = n => { setFilters({page: n}); document.getElementById("player-area").scrollTop = 0; };
  const nums = M.pageList(data.page, data.pages).map(n => {
    if (n == null) return h("span", {class: "vp-gap", "aria-hidden": "true", text: "\u2026"});
    const b = h("button", {type: "button", class: "button is-small vp-num" + (n === data.page ? " is-selected" : ""),
                           text: String(n), "aria-label": `Page ${n}`});
    if (n === data.page) b.setAttribute("aria-current", "page");
    b.onclick = () => { if (n !== data.page) go(n); };
    return b;
  });
  const prev = h("button", {type: "button", class: "button is-small", text: "Previous", disabled: data.page <= 1});
  const next = h("button", {type: "button", class: "button is-small", text: "Next", disabled: data.page >= data.pages});
  prev.onclick = () => go(data.page - 1);
  next.onclick = () => go(data.page + 1);
  return h("nav", {class: "vp", "aria-label": "Pages"},
    h("span", {class: "vp-showing", text: M.showingLabel(data.total, data.page, data.per)}),
    data.pages > 1 ? h("span", {class: "vp-pages"}, prev, ...nums, next) : null,
    h("label", {class: "vp-per"}, h("span", {text: "Per page"}), per));
}

function paintGallery(scrollTop) {
  const data = G.data;
  const area = document.getElementById("player-area");
  const f = G.filters;
  const yearlyMode = f.type === "yearly";
  const nothing = !data.total && !(data.yearly || []).length && !(data.failed || []).length;
  const wrap = h("div", {class: "gallery"}, filterBar(data));

  if (nothing) {
    const none = !state.videos.length;
    wrap.append(h("div", {id: "empty"},
      none ? "No videos yet." : "No videos match these filters.",
      h("br"),
      none ? ["Run ", h("code", {text: "build_timelapse.py"}), " to create some."] : null));
  } else {
    if (!yearlyMode && data.page === 1 && (data.yearly || []).length) {
      wrap.append(h("section", {class: "vg-section"},
        h("h2", {class: "vg-head"}, h("span", {text: "Yearly"})),
        h("div", {class: "vg-grid"}, ...data.yearly.map(makeYearlyCard))));
    }
    if (yearlyMode) {
      wrap.append(h("div", {class: "vg-grid"}, ...data.items.map(makeYearlyCard)));
    } else {
      M.monthSections(data.items, data.failed).forEach(sec => {
        wrap.append(h("section", {class: "vg-section"},
          h("h2", {class: "vg-head"}, h("span", {text: sec.label}),
            h("span", {class: "vg-count", text: String(sec.cards.length)})),
          h("div", {class: "vg-grid"}, ...sec.cards.map(c =>
            c.kind === "failed" ? makeFailedCard(c.failed) : makeVideoCard(c.item)))));
      });
    }
    wrap.append(pager(data));
  }
  area.replaceChildren(wrap);
  area.scrollTop = scrollTop || 0;
}

async function fetchGallery(filters) {
  const res = await fetch("/api/videos?" + M.videosQuery(filters));
  if (!res.ok) throw new Error("HTTP " + res.status);
  return res.json();
}

// opts.keep: a refresh (a build just finished, a video was deleted): redraw the
// gallery in place and leave an open player alone.
async function renderVideos(opts) {
  const area = document.getElementById("player-area");
  const keep = !!(opts && opts.keep) && !!G.data;
  const gen = ++G.gen;
  if (!keep) area.replaceChildren(gallerySkeleton());
  let data;
  try {
    data = await fetchGallery(G.filters);
  } catch (e) {
    if (gen !== G.gen || state.type !== "videos") return;
    const retry = h("button", {type: "button", class: "button is-small", text: "Retry"});
    retry.onclick = () => renderVideos();
    area.replaceChildren(h("div", {id: "empty"}, "Couldn't load the videos.", h("br"), retry));
    return;
  }
  if (gen !== G.gen || state.type !== "videos") return;
  // The server clamps a page past the end; the URL follows it.
  const clamped = data.page !== G.filters.page || data.per !== G.filters.per;
  G.filters.page = data.page;
  G.filters.per = data.per;
  G.data = data;
  paintGallery(keep ? area.scrollTop : 0);
  if (clamped) syncHash({replace: true});
  // A linked video is looked up in the full list, so wait for it (load() redraws
  // the gallery once it arrives).
  if (G.want && state.videosLoaded) {
    const want = G.want;
    G.want = null;
    const found = state.videos.find(v => sameVideo(v, want.key));
    if (found) openPlayer(found, {play: want.play, replace: true});
  }
}

// --- The player dialog ---------------------------------------------------------
function playerDialog() { return document.getElementById("player-dialog"); }

function playerPosition() {
  const d = G.data;
  const item = PLAYER.item;
  if (!d || !item) return null;
  const index = d.items.findIndex(v => sameVideo(v, item));
  return index < 0 ? null : {index, count: d.items.length, page: d.page, pages: d.pages};
}

// opts: trigger (the card, for the grow-from and focus-back), play (start at once;
// a click is a choice, a followed link is not), replace (the hash is rewritten, not
// pushed: stepping and opening never fill the history).
function openPlayer(item, opts) {
  opts = opts || {};
  const dlg = playerDialog();
  const gen = ++PLAYER.gen;
  cancelAnimationFrame(PLAYER.raf);
  PLAYER.item = item;
  PLAYER.times = null;
  if (opts.trigger) PLAYER.trigger = opts.trigger;
  G.player = {key: {camera: item.camera, type: item.type, label: item.label}};

  const video = h("video", {controls: true, muted: true, playsinline: true, preload: "metadata",
                            poster: item.poster || null});
  video.muted = true;
  video.src = item.url;
  // Metadata only until someone presses play; then let it buffer.
  video.addEventListener("play", () => { video.preload = "auto"; }, {once: true});

  const clock = h("span", {class: "player-clock mono", hidden: true, "aria-live": "off"});
  const stage = h("div", {class: "player-stage"}, video, clock);
  const spansBox = h("div", {class: "player-spans", hidden: true});
  const meta = h("p", {class: "player-meta", text: M.playerMeta(item, null)});

  const kind = item.type === "events" ? (item.tag ? M.tagTitle(item.tag) : "Event") : TYPE_NAMES[item.type];
  const closeBtn = h("button", {type: "button", class: "delete", "aria-label": "Close"});
  closeBtn.onclick = () => closePlayer();
  const head = h("div", {class: "player-head"},
    h("h2", {id: "player-title", class: "dialog-title player-title"},
      h("span", {class: "mono", text: item.camera}), ` \u00b7 ${kind} \u00b7 ${M.longDate(item)}`),
    closeBtn);

  const speedBtns = [0.5, 1, 2, 4].map(s => {
    const b = h("button", {type: "button", class: "button is-small speed" + (s === 1 ? " is-selected" : ""),
                           "aria-pressed": s === 1 ? "true" : "false", text: `${s}\u00d7`});
    b.onclick = () => {
      video.playbackRate = s;
      speedBtns.forEach(x => { x.classList.remove("is-selected"); x.setAttribute("aria-pressed", "false"); });
      b.classList.add("is-selected");
      b.setAttribute("aria-pressed", "true");
    };
    return b;
  });
  const dl = h("a", {class: "button is-small is-primary dl", download: true, text: "Download"});
  dl.href = item.url;
  const rebuildTitle = {daily: "Re-encode this day from the frames still on disk",
                        yearly: "Re-encode this year from its archived frames"}[item.type];
  const rebuildBtn = rebuildTitle
    ? h("button", {type: "button", class: "button is-small rebuild", title: rebuildTitle, text: "Rebuild"}) : null;
  const delBtn = h("button", {type: "button", class: "button is-small is-danger is-outlined del",
                              title: "Delete this video from disk", text: "Delete"});
  const controls = h("div", {class: "player-controls"},
    h("div", {class: "buttons has-addons ctl-speed", role: "group", "aria-label": "Playback speed"}, speedBtns),
    h("div", {class: "buttons ctl-actions"}, dl, rebuildBtn, delBtn));

  const pos = playerPosition();
  const olderPlan = pos && M.stepPlan(pos, "older");
  const newerPlan = pos && M.stepPlan(pos, "newer");
  const earlier = h("button", {type: "button", class: "button is-small pl-step", text: "\u2190 Earlier",
                               title: "Earlier video (left arrow)", disabled: !olderPlan});
  const later = h("button", {type: "button", class: "button is-small pl-step", text: "Later \u2192",
                             title: "Later video (right arrow)", disabled: !newerPlan});
  earlier.onclick = () => stepPlayer("older");
  later.onclick = () => stepPlayer("newer");
  const nearby = M.nearbyVideos(state.videos, item, 7);
  const strip = nearby.length > 1 ? h("div", {class: "player-strip", role: "group", "aria-label": "Nearby videos"},
    ...nearby.map(v => {
      const cur = sameVideo(v, item);
      const b = h("button", {type: "button", class: "ps-item" + (cur ? " is-current" : ""),
                             title: `${v.label}`, "aria-label": `${M.cardDate(v)}`},
        v.poster ? h("img", {src: v.poster, alt: "", loading: "lazy"}) : h("span", {class: "ps-blank"}),
        h("span", {class: "ps-label", text: v.type === "yearly" ? v.label : M.cardDate(v).replace(/^\w+, /, "")}));
      if (cur) b.setAttribute("aria-current", "true");
      b.onclick = () => { if (!cur) openPlayer(v, {replace: true, play: true}); };
      return b;
    })) : null;
  const nav = h("div", {class: "player-nav"}, earlier, later, strip);

  dlg.replaceChildren(head, meta, stage, spansBox, controls, nav);
  dlg.setAttribute("aria-labelledby", "player-title");

  if (rebuildBtn) {
    rebuildBtn.onclick = async () => {
      const source = item.type === "yearly" ? "its archived frames" : "the frames still on disk";
      if (!await confirmDialog({
        title: `Rebuild ${item.camera} ${item.label}?`,
        body: `Re-encodes it from ${source}. The existing video is only replaced once the new encode is verified.`,
        confirmLabel: "Rebuild", trigger: rebuildBtn,
      })) return;
      startBuild(item.label, item.camera, rebuildBtn, item.type);
    };
  }
  delBtn.onclick = () => deletePlayerVideo(item, delBtn);

  // Opening from a card adds ONE history entry, so the phone's Back closes the
  // player and leaves the gallery where it was. Stepping, the nearby strip and a
  // followed link rewrite that entry instead.
  const push = !dlg.open && !opts.replace;
  if (!dlg.open) {
    PLAYER.pushed = push ? M.videosHash(G.filters) : null;
    dlg.classList.remove("is-closing");
    dlg.showModal();
    const t = PLAYER.trigger;
    if (t && t.isConnected && t.getBoundingClientRect) {
      const a = t.getBoundingClientRect(), d = dlg.getBoundingClientRect();
      dlg.style.transformOrigin = `${a.left + a.width / 2 - d.left}px ${a.top + a.height / 2 - d.top}px`;
    }
  }
  (opts.play ? video : dlg.querySelector(".delete")).focus();
  if (opts.play) {
    const started = video.play();
    if (started && started.catch) started.catch(() => {});   // the controls are there
  }
  syncHash(push ? {} : {replace: true});
  loadPlayerFrames(item, gen, {video, clock, spansBox, meta});

  // The clock readout follows the frame on screen, smoothly while playing.
  const tick = () => {
    if (gen !== PLAYER.gen) return;
    const text = M.clockAt(PLAYER.times, video.currentTime, video.duration);
    if (text != null) { clock.hidden = false; clock.textContent = "clock " + text; }
    PLAYER.raf = video.paused ? 0 : requestAnimationFrame(tick);
  };
  const kick = () => { cancelAnimationFrame(PLAYER.raf); tick(); };
  ["play", "playing", "seeked", "timeupdate", "loadedmetadata"].forEach(ev => video.addEventListener(ev, kick));
}

// The frame clock and the event spans exist only for videos built with a
// .frames.json beside them; without one the player shows neither and says nothing.
async function loadPlayerFrames(item, gen, ui) {
  if (!item.frames) return;
  let data;
  try {
    const res = await fetch(item.frames);
    if (!res.ok) return;
    data = await res.json();
  } catch (e) { return; }
  const times = M.validFrames(data);
  if (!times || gen !== PLAYER.gen) return;
  PLAYER.times = times;
  ui.meta.textContent = M.playerMeta(item, times.length);
  const bars = M.eventBars(item.spans, times);
  if (bars.length) {
    ui.spansBox.hidden = false;
    ui.spansBox.setAttribute("role", "img");
    ui.spansBox.setAttribute("aria-label", "Events: " + bars.map(b => `${M.tagTitle(b.tag)} ${b.start}\u2013${b.end}`).join(", "));
    bars.forEach(b => {
      const el = h("span", {class: "player-span", title: `${M.tagTitle(b.tag)} ${b.start}\u2013${b.end}`});
      el.style.left = `${(b.left * 100).toFixed(3)}%`;
      el.style.width = `${(b.width * 100).toFixed(3)}%`;
      ui.spansBox.append(el);
    });
  }
  ui.video.dispatchEvent(new Event("timeupdate"));
}

async function stepPlayer(dir) {
  if (PLAYER.busy) return;
  const pos = playerPosition();
  const plan = pos && M.stepPlan(pos, dir);
  if (!plan) return;
  PLAYER.busy = true;
  try {
    let items = G.data.items;
    if (plan.page !== G.data.page) {
      const filters = Object.assign({}, G.filters, {page: plan.page});
      const data = await fetchGallery(filters);
      if (!data.items.length) return;
      G.filters = filters;
      G.data = data;
      items = data.items;
      paintGallery(0);
    }
    const target = plan.index === "last" ? items[items.length - 1] : items[plan.index];
    if (target) openPlayer(target, {replace: true, play: true});
  } catch (e) {
    toast("error", "Couldn't load the next video.");
  } finally {
    PLAYER.busy = false;
  }
}

function closePlayer(opts) {
  const dlg = playerDialog();
  if (!dlg || !dlg.open || dlg.classList.contains("is-closing")) return;
  PLAYER.gen += 1;
  cancelAnimationFrame(PLAYER.raf);
  const video = dlg.querySelector("video");
  if (video) { video.pause(); video.removeAttribute("src"); video.load(); }
  G.player = null;
  const trigger = PLAYER.trigger;
  PLAYER.trigger = null;
  PLAYER.item = null;
  const done = () => {
    dlg.classList.remove("is-closing");
    if (dlg.open) dlg.close();
    dlg.replaceChildren();
    if (trigger && trigger.isConnected) trigger.focus();
  };
  // Closed from the dialog (X, Escape, backdrop, Delete): if opening pushed the
  // entry and the gallery is still on the same filters, step back over it so a
  // later Back doesn't reopen the video; otherwise rewrite the entry in place.
  const pushed = PLAYER.pushed;
  PLAYER.pushed = null;
  if (!(opts && opts.fromHash) && state.type === "videos") {
    if (pushed && pushed === M.videosHash(G.filters)) history.back();
    else syncHash({replace: true});
  }
  if (reducedMotion()) { done(); return; }
  dlg.classList.add("is-closing");
  setTimeout(done, 120);
}

async function deletePlayerVideo(item, trigger) {
  if (!await confirmDialog({
    title: `Delete ${item.camera} ${item.label}?`,
    body: [`This removes the ${item.size_mb} MB video from disk.`, deleteHint(item)],
    confirmLabel: "Delete", danger: true, trigger,
  })) return;
  const url = `/api/videos/${encodeURIComponent(item.camera)}/${item.type}`
            + `/${encodeURIComponent(item.label)}.mp4`;
  let res, data;
  try {
    res = await fetch(url, {method: "DELETE"});
    data = await res.json();
  } catch (e) { toast("error", "Delete failed: " + e); return; }
  if (res.status === 401) {
    toast("error", "Deleting a video needs the Config-page passcode — open the Config tab and sign in first.");
    return;
  }
  if (data.error) { toast("error", "Delete failed: " + data.error); return; }
  toast("success", `Deleted ${item.camera} ${item.label}.`);
  if (data.warning) toast("warning", data.warning);
  state.videos = state.videos.filter(x => !sameVideo(x, item));
  closePlayer();
  renderVideos({keep: true});
}

(function wirePlayerDialog() {
  const dlg = playerDialog();
  if (!dlg) return;
  dlg.oncancel = e => { e.preventDefault(); closePlayer(); };          // Escape
  dlg.onclick = e => {                                                   // the backdrop
    if (e.target !== dlg) return;
    const r = dlg.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) closePlayer();
  };
  // Keys work only while the player is open: this listener sits on the dialog, and
  // the confirm dialog above it is a different element.
  dlg.addEventListener("keydown", e => {
    if (!dlg.open || e.altKey || e.ctrlKey || e.metaKey) return;
    const tag = e.target && e.target.tagName;
    if (tag === "SELECT" || tag === "INPUT" || tag === "TEXTAREA") return;
    if (e.key === "ArrowLeft") { e.preventDefault(); stepPlayer("older"); }
    else if (e.key === "ArrowRight") { e.preventDefault(); stepPlayer("newer"); }
    else if (e.key === " " && tag !== "BUTTON" && tag !== "A") {
      e.preventDefault();
      const video = dlg.querySelector("video");
      if (video) { if (video.paused) { const p = video.play(); if (p && p.catch) p.catch(() => {}); } else video.pause(); }
    }
  });
}());

// A hash that names the Videos view (typed, followed, or Back/Forward).
async function applyVideosHash(parsed) {
  if (state.type !== "videos") {
    if (!await confirmDiscardConfig("Leave Config")) {
      history.pushState(null, "", M.hashForSection(state.configSection));
      return;
    }
    state.type = "videos";
    G.filters = parsed.filters;
    G.want = parsed.v ? {key: parsed.v, play: false} : null;
    syncNav();
    refresh();
    return;
  }
  const changed = M.videosHash(G.filters) !== M.videosHash(parsed.filters);
  G.filters = parsed.filters;
  if (!parsed.v) {
    closePlayer({fromHash: true});
  } else if (!sameVideo(G.player && G.player.key, parsed.v)) {
    const found = state.videos.find(v => sameVideo(v, parsed.v));
    if (found) openPlayer(found, {replace: true});
  }
  if (changed) renderVideos();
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
    // "60% chance of rain": says what the number is a chance of (P3-8).
    span.append(" ", h("span", {class: "pct", text: M.chanceLabel(ev)}));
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
    line.textContent = M.chanceLabel(ev);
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
    if (M.isWeatherOffWarning(w)) {
      // A neutral (info) note with a way to the setting, not an accent-coloured alert.
      const open = h("button", {type: "button", class: "button is-small", text: "Open Location & weather"});
      open.onclick = () => { location.hash = M.hashForSection("weather"); };
      view.appendChild(h("div", {class: "notification is-info fc-note-info", role: "note"},
        h("span", {text: w}), open));
      return;
    }
    const note = document.createElement("div");
    note.className = "fc-note";
    note.textContent = w;
    view.appendChild(note);
  });

  const list = document.createElement("div");
  list.className = "fc-days";
  M.collapseQuietDays(data.days || []).forEach(item => {
    if (item.type === "quiet") {
      // A run of days with nothing expected is one line, not one row per day.
      list.appendChild(h("div", {class: "fc-day quiet"},
        h("span", {class: "fc-nothing", text: M.quietRunLabel(item)})));
      return;
    }
    const day = item.day;
    const label = fcDayLabel(day.date, day.lead_days);
    const when = label.when;
    const leadClass = day.lead_days <= 2 ? "lead-near" : day.lead_days <= 6 ? "lead-mid" : "lead-far";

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

function retentionText(r) {
  const forever = days => !days;
  return `Retention: snapshots ${forever(r.snapshot_days) ? "forever" : r.snapshot_days + " days"}`
    + ` \u00b7 daily video ${forever(r.daily_video_days) ? "forever" : r.daily_video_days + " days"}`
    + ` \u00b7 yearly video ${forever(r.yearly_video_years) ? "forever" : r.yearly_video_years + " years"}`
    + ` \u00b7 events ${forever(r.events_video_days) ? "forever" : r.events_video_days + " days"}`;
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

  // Four cards. The retention policy lives in the line under them (not in the
  // card labels), and the build-time average is in the footnote.
  const cards = [
    ["Disk used", `${s.disk_used_pct}%`, `${s.disk_free_gb} GB free of ${s.disk_total_gb} GB`],
    ["Snapshots (rolling)", fmtGB(s.snapshots_gb), `+${fmtGB(s.snapshots_gb_per_day)}/day`],
    ["Daily videos", fmtGB(s.daily_video_gb_total), `+${fmtGB(s.daily_video_gb_per_day)}/day`],
    ["Yearly archive frames", fmtGB(s.yearly_frames_gb), `+${fmtGB(s.yearly_gb_per_day)}/day`],
  ];
  const buildTimeNote = b.avg_minutes != null
    ? `Avg build time ${b.avg_minutes} min`
      + (b.samples ? ` (last ${(b.last_seconds / 60).toFixed(1)} min, ${b.samples} build(s) tracked)` : "")
    : "No builds recorded yet";

  const verdictText = {
    shortage: `Storage shortage: ${fmtGB(f.shortage_gb)} short` + (f.runway_label ? ` \u00b7 ${f.runway_label}` : ""),
    excess: `Storage headroom: ${fmtGB(f.excess_gb)} to spare`,
    runway: `Storage runway: ${f.runway_label}`,
  }[f.verdict] || "Storage forecast unavailable";
  const boundedNote = f.growth_needed_gb > 0
    ? `Tiers with retention set still need ${fmtGB(f.growth_needed_gb)} more before reaching their ${fmtGB(f.bounded_ceiling_gb)} ceiling.`
    : `Tiers with retention set are already at their steady-state size (${fmtGB(f.bounded_ceiling_gb)}).`;
  const unboundedNote = f.unbounded_gb_per_day > 0
    ? `Everything without a retention limit \u2014 always including the yearly archive frames, by design \u2014 grows at ${fmtGB(f.unbounded_gb_per_day)}/day (${fmtGB(f.unbounded_gb_per_year)}/year).`
    : `Every other tier has a retention limit, so total usage stops growing once each reaches it.`;

  const retentionLine = retentionText(r);

  const num = text => h("td", {class: "num", text});
  const camRows = Object.entries(data.cameras).map(([name, c]) => h("tr", null,
    h("td", {text: name}),
    num(`${c.avg_snapshot_kb} KB`),
    num(`${fmtGB(c.snapshots_gb_per_day)}/day`),
    num(`${c.daily_video_avg_mb} MB/day`),
    num(`${fmtGB(c.yearly_gb_per_day)}/day`),
    num(c.events_count ? fmtGB(c.events_gb_total) : "\u2014")));

  const refreshBtn = h("button", {type: "button", id: "storage-refresh",
                                  class: "button is-small storage-refresh", text: "Refresh now"});
  // The verdict comes first: it is the answer; the cards and table are the evidence.
  const view = h("div", {id: "storage-view"},
    h("div", {class: `forecast-banner forecast-${M.storageTone(f)}`},
      h("div", {class: "forecast-title", text: verdictText}),
      h("div", {class: "forecast-detail", text: `${boundedNote} ${unboundedNote}`}),
      s.heavy_day ? h("div", {class: "forecast-detail", text:
        `Heaviest of the last 14 complete days: ${s.heavy_day.date}, which added ${fmtGB(s.heavy_day.gb)}.`}) : null),
    h("div", {class: "stat-cards"}, cards.map(([label, val, sub]) =>
      h("div", {class: "stat-card"},
        h("div", {class: "stat-label", text: label}),
        h("div", {class: "stat-value", text: val}),
        h("div", {class: "stat-sub", text: sub})))),
    h("div", {class: "retention-line", text: retentionLine}),
    h("div", {class: "table-scroll"}, h("table", {class: "stat-table"},
      h("thead", null, h("tr", null, ["Camera", "Avg frame", "Snapshots", "Daily video", "Yearly archive", "Events"]
        .map((t, i) => h("th", {class: i ? "num" : null, text: t})))),
      h("tbody", null, camRows))),
    h("div", {class: "stat-footnote"},
      `${buildTimeNote} \u00b7 Updated ${data.generated_at} \u00b7 refreshed after each nightly build `, refreshBtn));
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
  wrong_size: "snapshot of the wrong size (kept in offsize/)",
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
    : kind === "thumbs"
      ? {kind: "thumbs", redo: true, camera: camera || null}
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
    toast("error", "Could not start the build: " + e);
    return false;
  }
  if (btn) { btn.disabled = false; btn.textContent = original; }
  if (res.status === 401) {
    toast("error", "Starting a build needs the Config-page passcode — open the Config tab and sign in first.");
    return false;
  }
  if (res.status === 409) {
    toast("error", "A build is already running. Only one runs at a time — wait for the header indicator to clear, then try again.");
    return false;
  }
  if (!res.ok || data.error) {
    toast("error", "Could not start the build: " + (data.error || res.status));
    return false;
  }
  // The web service only queues the build; the build runner starts it within seconds.
  toast("success", kind === "thumbs" ? "Queued: remaking the hover previews. Progress shows in the header."
                                      : `Build queued${label ? " for " + label : ""}. Progress shows in the header.`);
  pollBuildStatus();   // surface it in the header without waiting for the next tick
  return true;
}

// Pause / resume for one camera, with "Paused · resumes 18:00" beside it.
// `ctl` is {paused: {name: {since, until}}, repaint(): void}.
function pauseToggle(name, ctl) {
  const pause = (ctl.paused || {})[name];
  const label = M.pauseLabel(pause);
  const btn = h("button", {type: "button", class: "button is-small is-text",
    text: pause ? "Resume" : "Pause",
    title: pause ? `Resume capturing ${name}` : `Stop capturing ${name} until resumed (a deliberate pause is not counted as downtime)`});
  btn.onclick = async () => {
    btn.disabled = true;
    const r = await controlPost(pause ? "/api/control/resume" : "/api/control/pause", {camera: name});
    btn.disabled = false;
    if (!r.ok) {
      toast("error", r.status === 401
        ? "Pausing a camera needs the Config-page passcode \u2014 open the Config tab and sign in first."
        : controlRefusal(r, pause ? "Resume the camera" : "Pause the camera"));
      return;
    }
    toast("success", pause ? `Resumed ${name}.` : `Paused ${name}.`);
    ctl.repaint();
  };
  return h("span", {class: "avail-pause"},
    label ? h("span", {class: "avail-pause-label", text: label}) : null, btn);
}

function availCameraRow(c, pauseCtl) {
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
  if (pauseCtl) line.appendChild(pauseToggle(c.camera, pauseCtl));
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

  let control = null;
  try {
    const cres = await fetch("/api/control");
    if (cres.ok) control = await cres.json();
  } catch (e) { /* the page works without the pause toggles */ }

  area.innerHTML = `<div id="cameras-view"></div>`;
  const view = area.querySelector("#cameras-view");

  // One Build control, in the page header: date + camera + Build.
  const dateInput = h("input", {class: "input is-small", type: "date", "aria-label": "Date to build"});
  dateInput.value = new Date(Date.now() - 86400000).toISOString().slice(0, 10);
  dateInput.max = new Date().toISOString().slice(0, 10);
  const camSel = h("select", {"aria-label": "Camera to build"}, h("option", {value: "", text: "All cameras"}),
    ...state.cameras.map(cam => h("option", {value: cam, text: cam})));
  const go = h("button", {type: "button", class: "button is-small", text: "Build"});
  go.onclick = async () => {
    if (!dateInput.value) { toast("error", "Pick a date first."); return; }
    if (await startBuild(dateInput.value, camSel.value, go)) {
      go.textContent = "Started";
      setTimeout(() => { go.textContent = "Build"; }, 2500);
    }
  };
  view.appendChild(h("div", {class: "page-head"},
    h("div", null,
      h("h2", {class: "page-title", text: "Capture health"}),
      h("div", {class: "page-sub", text: "Frames captured against the schedule, last 14 days."})),
    h("div", {class: "build-row", role: "group", "aria-label": "Build videos for a date"},
      dateInput, selectWrap(camSel), go)));
  const manualLine = control && M.manualLine(control.events);
  if (manualLine) view.appendChild(h("div", {class: "avail-manual", role: "status", text: manualLine}));
  view.appendChild(explain("Build rebuilds the timelapse for a day from the frames still on disk. Only possible "
    + "while those frames survive the snapshot retention window — past that, the day is gone. "
    + "One build runs at a time.", "build-hint", "building videos"));

  // The API's days are local dates; today's card has no Build (the day isn't over).
  const now = new Date();
  const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
  (data.days || []).forEach(day => {
    const head = h("div", {class: "avail-head"}, h("span", {class: "avail-date", text: day.date}));
    if (day.date !== today) {
      const rebuild = h("button", {type: "button", class: "button is-small is-text", text: "Build",
        title: `Build ${day.date} for every camera`});
      rebuild.onclick = () => startBuild(day.date, "", rebuild);
      head.appendChild(rebuild);
    }
    const card = h("div", {class: "avail-day"}, head);
    const pauseCtl = control && day.date === today
      ? {paused: control.paused, repaint: renderAvailability} : null;
    (day.cameras || []).forEach(c => card.appendChild(availCameraRow(c, pauseCtl)));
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
  const sidebar = document.getElementById("sidebar");
  sidebar.innerHTML = "";
  sidebar.hidden = true;      // no form yet (or the passcode gate), so no section menu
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
  state.spriteRedo = data.sprite_redo || {queued: false};
  state.configWriteProblem = data.write_problem || null;
  state.configWarnings = Array.isArray(data.config_warnings) ? data.config_warnings : [];
  renderConfigForm(area);
}

// Passcode gate shown when the Config API is locked. Keeps the save/restart
// footer hidden — nothing to save until you're in.
function renderLogin(area) {
  document.getElementById("cfg-footer").classList.remove("visible");
  const wrap = document.createElement("div");
  wrap.id = "cfg-view";
  const card = document.createElement("div");
  card.className = "box cfg-section cfg-login";
  card.appendChild(h("h2", {class: "cfg-section-title", text: "Config page locked"}));
  card.appendChild(explain("This page can edit `config.yaml` and scan your network, so it's protected by "
    + "a passcode. Video browsing stays open — only the Config tab is gated."));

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

// One explanation: a one-sentence summary that is always visible and, when
// there is more to say, the rest in a native <details> fold ("More"). Text is
// split by M.splitHint and written with textContent, never parsed as markup.
// `about` names the field or group, so each fold's accessible name is
// "More about <field>" rather than 83 identical "More"s.
function explain(text, extraClass, about) {
  const {summary, more} = M.splitHint(text);
  const box = h("div", {class: "cfg-explain" + (extraClass ? " " + extraClass : "")});
  box.append(richText(h("p", {class: "help"}), summary));
  if (more) {
    box.append(h("details", {class: "more"},
      h("summary", about ? {text: "More", "aria-label": `More about ${about}`} : {text: "More"}),
      richText(h("p", {class: "more-body"}), more)));
  }
  return box;
}

// Marks a row/group as shown only while a rule holds (see M.ruleVisible). The
// element stays in the page, with `hidden`, so its value and explanation are
// still there when the switch it depends on is turned on.
function dep(rule, el) {
  el.dataset.dep = rule;
  return el;
}
function applyDeps() {
  document.querySelectorAll("#cfg-view [data-dep]").forEach(el => {
    el.hidden = !M.ruleVisible(state.configData, el.dataset.dep);
  });
}

// A horizontal Bulma field: label left, control right (stacked on a phone),
// the one-line hint under the control with the rest in a fold. `wide` lets the
// control take the full width (check groups, password picker, time zone).
let _fieldSeq = 0;
function fieldRow(labelText, hintText, controlEl, wide) {
  const id = "cfg-f" + (++_fieldSeq);
  const inputs = controlEl.matches("input, select")
    ? [controlEl] : [...controlEl.querySelectorAll("input, select")];
  let label;
  if (inputs.length === 1) {
    inputs[0].id = id;
    label = h("label", {class: "label", for: id, text: labelText});
  } else {
    // Several controls (radio group, password picker): a labelled group.
    label = h("span", {class: "label", id: id + "-label", text: labelText});
    controlEl.setAttribute("role", "group");
    controlEl.setAttribute("aria-labelledby", id + "-label");
  }
  const field = h("div", {class: "field"}, h("div", {class: "control"}, controlEl));
  if (hintText) field.append(explain(hintText, "", labelText));
  // A quiet tag for the two settings that do not apply at once (next build, restart).
  const pathEl = controlEl.dataset.path ? controlEl : controlEl.querySelector("[data-path]");
  const when = pathEl ? M.appliesTag(pathEl.dataset.path) : null;
  return h("div", {class: "field is-horizontal cfg-field" + (wide ? " is-wide" : "")},
    h("div", {class: "field-label is-normal"}, label,
      when ? h("span", {class: `apply-tag is-${when.kind}`, title: when.title, text: when.text}) : null),
    h("div", {class: "field-body"}, field));
}

function textField(path, opts) {
  opts = opts || {};
  const input = document.createElement("input");
  input.className = "input is-small";
  input.type = "text";
  input.dataset.path = path;
  if (opts.mono) input.classList.add("is-mono");   // hosts, paths, ids: Geist Mono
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
  input.dataset.path = path;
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
  input.dataset.path = path;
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
  select.dataset.path = path;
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

// A select whose options show a label but store a value: [[value, label], ...].
function labelledSelectField(path, options, opts) {
  opts = opts || {};
  const select = document.createElement("select");
  select.dataset.path = path;
  const current = cfgGet(path, opts.default);
  options.forEach(([value, label]) => {
    const o = document.createElement("option");
    o.value = value;
    o.textContent = label;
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
  input.dataset.path = path;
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
  wrap.dataset.path = "capture.timezone";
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
  wrap.dataset.path = path;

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
  group.dataset.path = path;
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

// Config is one section at a time, picked from the section menu (the sidebar on
// a desktop, a <select> above the form on a phone) and recorded in the URL hash.
// The section body is rebuilt on every switch from state.configData, which is
// the only source of truth, so switching sections can never lose an edit.
// Never call renderConfig() for that: it refetches GET /api/config.
const CONFIG_BUILDERS = {
  capture: () => buildCaptureSection(),
  weather: () => buildWeatherSection(),
  video: () => buildVideoSection(),
  yearly: () => buildYearlySection(),
  events: () => buildEventsSection(),
  storage: () => buildStorageSection(),
  cameras: () => buildCamerasSection(),
  homeassistant: () => buildHomeAssistantSection(),
  web: () => buildWebSection(),
};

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

function buildSectionMenu() {
  const nav = h("nav", {class: "menu cfg-menu", "aria-label": "Config sections"});
  nav.append(h("p", {class: "menu-label", text: "Settings"}));
  const list = h("ul", {class: "menu-list"});
  M.CONFIG_SECTIONS.forEach(sec => list.append(h("li", null,
    h("a", {href: M.hashForSection(sec.id), "data-section": sec.id, text: sec.title}))));
  nav.append(list);
  return nav;
}

function renderConfigForm(area) {
  if (!M.isSectionId(state.configSection)) state.configSection = M.DEFAULT_SECTION;
  const wrap = h("div", {id: "cfg-view"});

  // On a phone the sidebar menu is hidden and this <select> takes its place.
  const phoneSelect = h("select", {id: "cfg-section-select", "aria-label": "Config section"});
  M.CONFIG_SECTIONS.forEach(sec => phoneSelect.append(h("option", {value: sec.id, text: sec.title})));
  phoneSelect.onchange = () => { location.hash = M.hashForSection(phoneSelect.value); };
  wrap.append(h("div", {class: "cfg-phone-nav"},
    h("div", {class: "select is-small is-fullwidth"}, phoneSelect)));
  // RL-54: say so up front when the file can't be saved from here, or when two
  // config files exist. Text only (textContent), never markup.
  const notes = [];
  if (state.configWriteProblem) {
    notes.push(h("div", {id: "cfg-write-problem", class: "notification is-warning", role: "alert", text: state.configWriteProblem}));
  }
  (state.configWarnings || []).forEach(w => notes.push(h("div", {class: "notification is-warning cfg-config-warning", text: String(w)})));
  notes.forEach(n => wrap.append(n));
  wrap.append(h("div", {id: "cfg-section-body"}));

  area.innerHTML = "";
  area.appendChild(wrap);

  const sidebar = document.getElementById("sidebar");
  sidebar.replaceChildren(buildSectionMenu());
  sidebar.hidden = false;

  renderConfigSection();
  // Dirty = the config now differs from this snapshot. Taken AFTER the first
  // render (and after migrateConfig ran at load), so what the screen shows,
  // not what the file held, is the baseline: opening the page is never a change.
  state.cfgSnapshot = M.snapshotConfig(state.configData);
  // Edits arrive as input/change events bubbling up from the fields; buttons
  // that reshape the config (add/remove camera) call renderConfigSection(),
  // which refreshes the dependents and the indicator itself.
  const onEdit = () => { applyDeps(); updateCfgDirty(); };
  wrap.addEventListener("input", onEdit);
  wrap.addEventListener("change", onEdit);

  // The save/restart bar lives in #cfg-footer, a flex sibling of #player-area
  // (not inside the scrolling content) so it's always visible at the bottom
  // without ever overlapping content as you scroll through a long form.
  const footer = document.getElementById("cfg-footer");
  footer.innerHTML = "";
  footer.classList.add("visible");

  // Validation problems from a refused save, above the buttons.
  const problems = h("div", {id: "cfg-problems", class: "notification is-danger", role: "alert", hidden: true});
  const showProblems = (error, list) => {
    problems.replaceChildren(...M.compactChildren([h("strong", {text: String(error)}),
      list && list.length ? h("ul", null, ...list.map(x => h("li", {text: String(x)}))) : null]));
    problems.hidden = false;
  };

  const msg = h("span", {class: "cfg-msg"});
  const dirtyEl = h("span", {id: "cfg-dirty", class: "cfg-dirty", hidden: true});

  // The one primary button on the page. Disabled until something changed.
  const saveBtn = h("button", {id: "cfg-save", type: "button", class: "button is-small is-primary", text: "Save", disabled: true});
  saveBtn.onclick = async () => {
    msg.className = "cfg-msg";
    msg.textContent = "Saving…";
    problems.hidden = true;
    state.cfgSaving = true;
    saveBtn.disabled = true;
    // What this save changes, judged against the snapshot taken before it (P3-2).
    const changes = M.classifyChanges(state.cfgSnapshot, state.configData);
    try {
      const res = await fetch("/api/config", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(state.configData),
      });
      const data = await res.json();
      if (data.error) {
        msg.textContent = "";
        showProblems(data.error, data.problems);
      } else {
        const warns = data.warnings || [];
        // Saved: what's on screen is now what's on disk.
        state.cfgSnapshot = M.snapshotConfig(state.configData);
        applyAccent(cfgGet("webapp.accent_color", null));
        // Autoplay too: the next video view this page opens follows the saved
        // value, without a reload (other open tabs pick it up on their next load).
        state.autoplay = cfgGet("webapp.autoplay", false) === true;
        // The Restart button turns warning-coloured only while a restart is really pending.
        const restart = data.restart_needed || [];
        setRestartPending(M.restartServices(restart).length > 0);
        state.cfgConfirmSeq++;   // a save that needs no capture poll still ends an older one
        if (warns.length) {
          msg.className = "cfg-msg error";
          msg.textContent = "Saved, but: " + warns.join(" ");
        } else {
          const show = confirm => {
            const m = M.savedMessage(restart, confirm, changes);
            msg.className = "cfg-msg " + m.cls;
            // The server adds a sentence only for a storage.root change.
            msg.textContent = m.text + (data.note && data.note !== "Saved." ? " "
              + data.note.replace(/^Saved\.\s*/, "") : "");
          };
          show(null);
          if (M.needsCaptureConfirm(changes) && data.signature_key) {
            confirmCaptureApplied(data.signature_key, show);
          }
        }
      }
    } catch (e) {
      msg.textContent = "";
      showProblems("Save failed", [String(e)]);
    }
    state.cfgSaving = false;
    updateCfgDirty();
  };

  // The accent is the one setting the server stamps into the page when it
  // serves it (<html data-accent>), so a save would otherwise show only after
  // a reload. Same name mapping as the server (M.resolveAccent).
  function applyAccent(name) {
    document.documentElement.setAttribute("data-accent", M.resolveAccent(name));
  }

  // Poll until capture reports the signature we just wrote (RL-26), or give up.
  // A newer save cancels an older poll.
  async function confirmCaptureApplied(key, show) {
    const seq = ++state.cfgConfirmSeq;
    const started = Date.now();
    for (;;) {
      await new Promise(r => setTimeout(r, 1000));
      if (seq !== state.cfgConfirmSeq) return;
      let status = null;
      try {
        const res = await fetch("/api/capture-config");
        if (res.ok) status = await res.json();
      } catch (e) { /* treat as "not yet" */ }
      if (seq !== state.cfgConfirmSeq) return;
      const verdict = M.captureConfirm(key, status, Date.now() - started);
      if (verdict.done) { show(verdict); return; }
    }
  }

  const restartBtn = h("button", {type: "button", id: "cfg-restart", class: "button is-small",
    text: "Restart services",
    title: "Restarts reolapse-capture and reolapse-web (systemd deployments only)"});
  // Warning-coloured only while a saved setting is waiting on a restart; Save stays
  // the page's one primary button. Cleared by a later save that needs none.
  function setRestartPending(on) {
    state.restartPending = on;
    restartBtn.classList.toggle("is-warning", on);
  }
  setRestartPending(false);
  restartBtn.onclick = async () => {
    // A restart reloads the page, so unsaved edits would go with it.
    if (configDirty() && !await confirmDialog({
      title: "Restart without your changes?",
      body: "You have unsaved Config changes. A restart will not include them and they will be lost.",
      confirmLabel: "Restart anyway", danger: true, trigger: restartBtn,
    })) return;
    if (!await confirmDialog({
      title: "Restart services?",
      body: "Restarts the capture and web services now. The page will briefly disconnect.",
      confirmLabel: "Restart", trigger: restartBtn,
    })) return;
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

  const fine = h("span", {class: "cfg-footnote",
    text: "Saves keep a backup in config/config.yaml.bak; comments in the file aren't kept."});
  footer.append(problems, saveBtn, restartBtn, dirtyEl, msg, fine);
  updateCfgDirty();
}

// "N unsaved changes" in the footer, and Save enabled only while there are some.
function updateCfgDirty() {
  const n = M.dirtyCount(state.cfgSnapshot, state.configData);
  const el = document.getElementById("cfg-dirty");
  if (el) { el.textContent = M.dirtyLabel(n); el.hidden = n === 0; }
  const save = document.getElementById("cfg-save");
  if (save) {
    save.disabled = M.saveDisabled(n, state.cfgSaving, state.configWriteProblem);
    if (state.configWriteProblem) save.title = state.configWriteProblem; else save.removeAttribute("title");
  }
}

// A page reload or tab close would lose unsaved Config edits too.
window.addEventListener("beforeunload", e => {
  if (configDirty()) { e.preventDefault(); e.returnValue = ""; }
});

// Rebuilds #cfg-section-body for the active section. Always a full rebuild
// rather than caching sections and toggling display: several hints (the
// per-camera ones in particular) are computed from *global* config values at
// build time, so a card built before you edited, say, the global capture
// interval would keep showing the stale number until this runs again. Cheap:
// one section, no network. Safe: every field writes through to
// state.configData on input/change via cfgSet, so the DOM is never the source
// of truth and a rebuild can't lose an edit; only transient, non-field state
// (an in-progress network scan, a typed-but-unsubmitted passcode) resets.
function renderConfigSection() {
  const body = document.getElementById("cfg-section-body");
  body.replaceChildren(CONFIG_BUILDERS[state.configSection]());
  applySectionTags(body);
  document.querySelectorAll("#sidebar [data-section]").forEach(a => {
    const on = a.dataset.section === state.configSection;
    a.classList.toggle("is-active", on);
    if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  const select = document.getElementById("cfg-section-select");
  if (select) select.value = state.configSection;
  applyDeps();
  updateCfgDirty();
}

// One "Next build" tag on the section heading when most fields share it, and
// per-field tags only where a field differs (M.sectionTagPlan). Runs after the
// builder, so fieldRow and sensitivityGroup keep tagging on their own.
function applySectionTags(body) {
  const rows = [...body.querySelectorAll(".cfg-field")];
  const pathOf = row => { const el = row.querySelector("[data-path]"); return el ? el.dataset.path : null; };
  const plan = M.sectionTagPlan(rows.map(pathOf).filter(Boolean));
  if (!plan.heading) return;
  const tagEl = t => h("span", {class: `apply-tag is-${t.kind}`, title: t.title, text: t.text});
  const title = body.querySelector(".cfg-section-title");
  if (title) title.append(tagEl(plan.heading));
  rows.forEach(row => {
    const label = row.querySelector(".field-label");
    if (!label) return;
    label.querySelectorAll(".apply-tag").forEach(el => el.remove());
    const path = pathOf(row);
    const t = path ? plan.fieldTag(path) : null;
    if (t) label.append(tagEl(t));
  });
  body.querySelectorAll(".cfg-subsection h3 .apply-tag.is-build").forEach(el => el.remove());
}

function showConfigSection(id) {
  state.configSection = M.isSectionId(id) ? id : M.DEFAULT_SECTION;
  renderConfigSection();
  document.getElementById("player-area").scrollTop = 0;
}

// The box every section sits in: its title, and a link to the wiki page that
// covers it (an extra, never a replacement for the hints on the page).
function sectionBox(id) {
  const meta = M.CONFIG_SECTIONS.find(x => x.id === id);
  return h("section", {class: "box cfg-section", "aria-labelledby": "cfg-title"},
    h("div", {class: "cfg-section-head"},
      h("h2", {id: "cfg-title", class: "cfg-section-title", text: meta.title}),
      h("a", {class: "cfg-docs", href: M.docsUrl(id), target: "_blank", rel: "noopener noreferrer",
              text: "Docs", title: "Open the wiki page for " + meta.title})));
}

// A bordered group inside a section: heading, optional one-sentence intro.
function groupBox(title, intro) {
  const box = h("div", {class: "cfg-subsection"}, h("h3", {text: title}));
  if (intro) box.append(explain(intro, "", title));
  return box;
}

// Passcode controls: a group, not a section of its own (it opens "Web UI & access").
function buildAccessGroup() {
  const enabled = state.authEnabled;
  const box = groupBox("Config page access");
  box.append(explain(
    (enabled
      ? "A passcode is protecting this page and its network-scan / config-write "
        + "endpoints. Video browsing stays open to anyone on the LAN."
      : "This page can rewrite `config.yaml` and scan your network, "
        + "but is currently **open to anyone on the LAN**. Set a "
        + "passcode to gate it (video browsing stays open either way).")
    + " The passcode is stored only as a salted hash in `config.yaml` — "
    + "the value you type is never saved anywhere in the clear."));

  const msg = h("div", {class: "cfg-msg"});

  const pwInput = h("input", {class: "input is-small", type: "password",
    "aria-label": enabled ? "New passcode" : "Passcode",
    placeholder: enabled ? "New passcode" : "Passcode (min 4 chars)"});

  // `ask`: {title, body, confirmLabel, danger, trigger} for a dialog before sending.
  const post = async (payload, ask) => {
    if (ask && !await confirmDialog(ask)) return;
    // Success re-fetches the config to show the new locked/open state, which
    // would drop any unsaved edits - so ask before sending, not after.
    if (!await confirmDiscardConfig("Continue")) return;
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

  // Not primary: Save in the footer is the page's one primary button.
  const setBtn = h("button", {type: "button", class: "button is-small",
    text: enabled ? "Change passcode" : "Set passcode"});
  setBtn.onclick = () => {
    if (!pwInput.value || pwInput.value.length < 4) {
      msg.className = "cfg-msg error";
      msg.textContent = "Passcode must be at least 4 characters.";
      return;
    }
    post({passcode: pwInput.value}, enabled ? {
      title: "Change the passcode?", body: "All current sessions will be logged out.",
      confirmLabel: "Change passcode", trigger: setBtn} : null);
  };

  const row = h("div", {class: "cfg-login-row"}, pwInput, setBtn);

  if (enabled) {
    const lockBtn = h("button", {type: "button", class: "button is-small", text: "Lock now",
      title: "Log out this browser; you'll need the passcode again to reopen Config."});
    lockBtn.onclick = async () => {
      if (!await confirmDiscardConfig("Lock the page", lockBtn)) return;
      try { await fetch("/api/auth/logout", {method: "POST"}); } catch (e) {}
      renderConfig();
    };
    const removeBtn = h("button", {type: "button", class: "button is-small is-danger is-outlined",
      text: "Remove passcode",
      title: "Disable the gate — the Config page becomes open to anyone on the LAN."});
    removeBtn.onclick = () => post({clear: true}, {
      title: "Remove the passcode?", body: "The Config page will be open to anyone on the LAN.",
      confirmLabel: "Remove passcode", danger: true, trigger: removeBtn});
    row.append(lockBtn, removeBtn);
  }

  box.append(row, msg);
  return box;
}


// The Cameras section: intro hint, a picker + "+ Add" side by side, the selected
// camera's card, then network discovery. Camera selection is by index, not
// name — config field paths are index-based (cameras.${i}.name) and names
// are user-editable and transiently non-unique (every "+ Add" starts a
// camera out named "new-camera"; validate_config only catches duplicates at
// save) — so state.configCameraIndex, not the camera's name, is the source
// of truth for which card is showing.
function buildCamerasSection() {
  const sec = sectionBox("cameras");
  sec.appendChild(explain(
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
    onSelect: value => { state.configCameraIndex = parseInt(value, 10); renderConfigSection(); },
  }));

  const addBtn = document.createElement("button");
  addBtn.type = "button";
  addBtn.className = "button is-small";
  addBtn.textContent = "+ Add camera manually";
  addBtn.onclick = () => {
    if (!state.configData.cameras) state.configData.cameras = [];
    state.configData.cameras.push({
      name: "new-camera", host: "", channel: 0, username: "admin",
      password: "${REOLINK_PASSWORD}", https: true, verify_ssl: false,
    });
    state.configCameraIndex = state.configData.cameras.length - 1;
    renderConfigSection();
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
    renderConfigSection();
  };
  head.appendChild(title);
  head.appendChild(rm);
  card.appendChild(head);

  card.appendChild(fieldRow("Name", "Used in folder and file names for this camera's snapshots and "
    + "videos (data/snapshots/<name>/...) — letters, digits, and dashes only, no spaces.",
    textField(`cameras.${i}.name`, {mono: true})));
  card.appendChild(fieldRow("Host", "The device ReoLapse talks to for this camera: either the camera's "
    + "own IP (full resolution, no NVR dependency), or your NVR's IP. Use the NVR's IP if you'd rather pull every camera "
    + "through one device and credential.", textField(`cameras.${i}.host`, {mono: true})));
  card.appendChild(fieldRow("Channel", "0 when Host above is the camera itself. When Host is an NVR, "
    + "this is that camera's channel number on it (check the NVR's own UI, or use Discover below).",
    numberField(`cameras.${i}.channel`, {default: 0})));
  card.appendChild(fieldRow("Username", "The login name for this camera/NVR account. A dedicated, "
    + "least-privilege account is safer than reusing your admin login.", textField(`cameras.${i}.username`, {mono: true})));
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
    card.appendChild(explain("This camera has a PTZ home-position quarantine configured "
      + "— not editable here yet; edit config.yaml directly to change it "
      + "(it will be preserved as-is when you save from this page).", "cfg-gap"));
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

  const box = groupBox("Capture schedule",
    "These start out following the global capture settings. Change one and it "
    + "applies to this camera only — useful for pointing a single camera at the dark hours "
    + "(overnight wildlife, a moonrise) while the rest keep shooting daylight.");

  box.appendChild(fieldRow("Auto daylight window",
    "Capture around real sunrise/sunset for this camera instead of a fixed clock window. "
    + `Global setting is currently ${gEnabled ? "on" : "off"}.`,
    checkboxField(`cameras.${i}.daylight_window.enabled`, {default: gEnabled})));

  const modeRow = dep(`cam:${i}:window`, fieldRow("Window mode",
    "\"day\" captures during daylight; \"night\" captures the opposite — the dark hours only. "
    + "A night spans midnight and is saved as one continuous video (built automatically ~5 min "
    + "after this camera's dawn window closes), so night videos aren't cut off at midnight.",
    selectField(`cameras.${i}.daylight_window.mode`, ["day", "night"], {default: gMode})));
  box.appendChild(modeRow);

  const bufferRow = dep(`cam:${i}:window`, fieldRow("Daylight buffer (minutes)",
    "In day mode, widens the window by this many minutes each side (start before sunrise, stop "
    + "after sunset). In night mode it's the inverse — trims that much twilight off each end.",
    numberField(`cameras.${i}.daylight_window.buffer_minutes`, {default: gBuffer, min: 0})));
  box.appendChild(bufferRow);

  box.appendChild(fieldRow("Capture interval (seconds)",
    "How often to grab a frame from this camera. A night camera covering the dark hours adds "
    + "roughly as many hours again as a daytime one, so a slower interval here is the simplest "
    + `way to keep disk growth flat. Global setting is ${gInterval}s; minimum is 10s.`,
    numberField(`cameras.${i}.interval_seconds`, {default: gInterval, min: 10})));

  // Mode and buffer only mean anything while the daylight window is on
  // (rule cam:<i>:window; applyDeps shows and hides them).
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

  const box = groupBox("Weather events");

  if (!anyEvents) {
    box.appendChild(explain("No event tagging is switched on for this setup yet — see Location & "
      + "weather. This setting takes effect once it is."));
  }

  box.appendChild(fieldRow("Follow weather events",
    `On: this camera speeds up to the burst interval while a ${tagList} tag is active, and gets `
    + "its own event clip for each of those spans. Off: it ignores events entirely — it holds "
    + "its normal capture interval through the storm and no event clips are built from its "
    + "frames. Turn it off for a camera the weather isn't visible from — indoors, a doorway, a "
    + "tight framing — where the extra frames are just disk and the clip is a video of nothing "
    + "happening. Frames still get tagged either way, so the metadata stays complete.",
    checkboxField(`cameras.${i}.events_enabled`, {default: true})));

  const inclRow = dep(`cam:${i}:events`, fieldRow("Include event frames in daily video",
    "Overrides the global Daily video setting for this camera only. Off leaves this camera's "
    + `burst frames out of its daily video; on weaves them in. The global setting is currently `
    + `${gInclude ? "on" : "off"}, and this follows it until you touch this checkbox. Only `
    + "applies while Follow weather events above is on — a camera that ignores events never "
    + "captured anything extra to leave out.",
    checkboxField(`cameras.${i}.include_events_in_daily`, {default: gInclude})));
  box.appendChild(inclRow);
  // Meaningless while this camera ignores events: rule cam:<i>:events.

  return box;
}

function buildDiscoverySection() {
  const box = document.createElement("div");
  box.className = "cfg-discover";
  box.appendChild(explain("Scan the local network for Reolink cameras/NVRs. This only probes devices "
    + "— nothing is added to your config until you identify one with credentials and click Add."));

  const scanBtn = document.createElement("button");
  scanBtn.type = "button";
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
        results.appendChild(h("div", {class: "help", text: `No Reolink devices found on ${data.subnet}.0/24.`}));
      } else {
        data.found.forEach(dev => results.appendChild(buildDiscoveredDeviceItem(dev)));
      }
    } catch (e) {
      results.appendChild(h("div", {class: "help", text: `Scan failed: ${e}`}));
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
      idResult.replaceChildren(h("div", {class: "help", text: "Enter username and password first."}));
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
        idResult.replaceChildren(h("div", {class: "help", text: String(data.error)}));
      } else {
        const infoLine = document.createElement("div");
        infoLine.className = "help";
        infoLine.textContent = `${data.model || "Unknown model"} — ${data.name || dev.ip}`;
        idResult.appendChild(infoLine);
        const channels = (data.channels && data.channels.length)
          ? data.channels : [{channel: 0, name: data.name || dev.ip}];
        channels.forEach(ch => {
          const addBtn = document.createElement("button");
          addBtn.type = "button";
          addBtn.className = "button is-small";   // Save is the page's one primary button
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
            renderConfigSection();
          };
          idResult.appendChild(addBtn);
        });
      }
    } catch (e) {
      idResult.replaceChildren(h("div", {class: "help", text: `Identify failed: ${e}`}));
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
  const sec = sectionBox("capture");
  sec.appendChild(fieldRow("Time zone", "Used for capture timing and day boundaries. Auto-detected from your "
    + "location (ZIP or latitude/longitude in Location & weather) by default. Tick \"Set manually\" to pick "
    + "a zone yourself — handy if auto-detection is wrong or you haven't set a location.",
    timezoneField(), true));
  sec.appendChild(fieldRow("Interval (seconds)", "How often each camera grabs a snapshot. This is the biggest "
    + "lever on both video smoothness and disk use — 60s (one frame/minute) gives a ~48s daily video at 30fps; "
    + "halving it doubles frame count, storage, and video length alike. Minimum 10s — faster polling risks "
    + "overloading the camera/NVR.",
    numberField("capture.interval_seconds", {default: 60, min: 10})));
  sec.appendChild(fieldRow("Check snapshot resolution",
    "Asks each camera what resolution its main stream is set to, and keeps a snapshot of any other size "
    + "(the camera sometimes answers with its small sub-stream picture) in the day's offsize/ folder instead "
    + "of the timelapse. Those frames count as missed on Camera availability. Turn it off if a camera "
    + "misbehaves when asked; a camera that cannot be asked is simply not checked.",
    checkboxField("capture.resolution_check", {default: true})));
  sec.appendChild(fieldRow("Auto daylight window",
    "Instead of a fixed clock window, computes actual sunrise/sunset for your location each day and captures "
    + "only within it (plus the buffer below). Useful for cameras that switch to IR/black-and-white at night — "
    + "this keeps those frames out of the timelapse. Overrides Start/End time below when on; needs a location "
    + "(ZIP or lat/lon) set in Location & weather.",
    checkboxField("capture.daylight_window.enabled", {default: false})));
  sec.appendChild(dep("daylight", fieldRow("Window mode",
    "With Auto daylight window on: \"day\" captures during daylight (the default); \"night\" captures the "
    + "opposite — the dark hours only. A night spans midnight and is saved as one continuous video (built "
    + "automatically ~5 min after the dawn window closes), so you get night-only timelapses that aren't cut off "
    + "at midnight.",
    selectField("capture.daylight_window.mode", ["day", "night"], {default: "day"}))));
  sec.appendChild(dep("daylight", fieldRow("Daylight buffer (minutes)",
    "In day mode, widens the window by this many minutes each side (start before sunrise, stop after sunset). "
    + "In night mode it's the inverse — trims that much twilight off each end of the night. Only matters when "
    + "Auto daylight window above is on.",
    numberField("capture.daylight_window.buffer_minutes", {default: 0}))));
  sec.appendChild(dep("fixedWindow", fieldRow("Start time (HH:MM)", "Fixed daily start time for capture, e.g. \"05:30\". Empty "
    + "means capture all day. Ignored whenever Auto daylight window above is on.",
    textField("capture.start_time", {placeholder: "05:30"}))));
  sec.appendChild(dep("fixedWindow", fieldRow("End time (HH:MM)", "Fixed daily stop time for capture, e.g. \"21:30\". Ignored "
    + "whenever Auto daylight window above is on.",
    textField("capture.end_time", {placeholder: "21:30"}))));
  return sec;
}

function buildWeatherSection() {
  const sec = sectionBox("weather");

  const hasLatLon = cfgGet("events.latitude", null) != null;
  const zipRadio = h("input", {type: "radio", name: "locmode", value: "zip"});
  const latRadio = h("input", {type: "radio", name: "locmode", value: "latlon"});
  zipRadio.checked = !hasLatLon;
  latRadio.checked = hasLatLon;
  sec.appendChild(fieldRow("Location", null, h("div", {class: "cfg-radio-group"},
    h("label", {class: "radio"}, zipRadio, " US ZIP code"),
    h("label", {class: "radio"}, latRadio, " Latitude/longitude")), true));

  const zipRow = fieldRow("ZIP code", "US ZIP code, resolved to latitude/longitude via zippopotam.us (free, "
    + "no API key). Used by Storm/snow/rain tagging (required), and optionally by Moon event and Season "
    + "tagging below and Auto daylight window in Capture.",
    textField("events.zip", {mono: true, placeholder: "12345"}));
  const latRow = fieldRow("Latitude", "Decimal degrees (e.g. 38.7906). Use this instead of ZIP code if you're "
    + "outside the US, or want to skip the ZIP lookup.", numberField("events.latitude", {step: "0.0001"}));
  const lonRow = fieldRow("Longitude", "Decimal degrees (e.g. -89.8339). Paired with Latitude above.",
    numberField("events.longitude", {step: "0.0001"}));
  zipRow.hidden = hasLatLon;
  latRow.hidden = !hasLatLon;
  lonRow.hidden = !hasLatLon;
  sec.appendChild(zipRow);
  sec.appendChild(latRow);
  sec.appendChild(lonRow);

  zipRadio.onchange = () => {
    if (!zipRadio.checked) return;
    zipRow.hidden = false; latRow.hidden = true; lonRow.hidden = true;
    cfgSet("events.latitude", null);
    cfgSet("events.longitude", null);
  };
  latRadio.onchange = () => {
    if (!latRadio.checked) return;
    zipRow.hidden = true; latRow.hidden = false; lonRow.hidden = false;
    cfgSet("events.zip", null);
  };

  sec.appendChild(fieldRow("Storm/snow/rain tagging", "Polls NWS alerts (US only) and Open-Meteo for active "
    + "storm/snow/rain conditions and tags matching frames. It can also switch capture to the faster Burst interval "
    + "below while a Burst tag is active. Requires a location (ZIP or lat/lon, set above) — if left on without "
    + "one, this tagging is silently skipped and a warning is logged.",
    checkboxField("events.weather_enabled", {default: false})));
  sec.appendChild(fieldRow("Moon event tagging", "Computes real moon events locally (via Skyfield): full, "
    + "blue, and harvest moon, plus blood moon (total lunar eclipse) and partial lunar eclipse. No location "
    + "required — moon phase is the same instant everywhere on Earth; a location is only used to skip tagging "
    + "an eclipse when the Moon isn't actually above your horizon. First use downloads a ~17 MB ephemeris file.",
    checkboxField("events.lunar_enabled", {default: false})));
  sec.appendChild(fieldRow("Season tagging", "Tags every frame and video with the current astronomical season "
    + "(spring/summer/fall/winter). No location required — defaults to Northern Hemisphere; set a location "
    + "above to get correct seasons south of the equator.",
    checkboxField("events.season_enabled", {default: false})));
  sec.appendChild(dep("weather", fieldRow("Poll interval (minutes)", "How often to check NWS alerts and Open-Meteo for "
    + "current weather conditions. Only relevant when Storm/snow/rain tagging above is on.",
    numberField("events.poll_minutes", {default: 5}))));
  sec.appendChild(dep("weather", fieldRow("Burst interval (seconds)", "Capture interval used instead of the normal "
    + "Capture > Interval (seconds) while any tag below is active — pick a value that evenly divides the "
    + "normal interval so timing stays predictable, e.g. 10s bursts within a 60s normal interval.",
    numberField("events.burst_interval_seconds", {default: 10, min: 10}))));
  sec.appendChild(dep("weather", fieldRow("Burst tags", "Which active tags switch capture to the faster Burst interval above "
    + "— e.g. capture more frequently during an actual storm so the event clip (see Event clips) "
    + "has enough footage.",
    tagCheckGroup("events.burst_tags", ["storm", "wind", "snow", "rain"]), true)));

  // Shared limitation for both sliders below, stated once rather than in
  sec.appendChild(dep("weather", explain("The sliders below tune the Open-Meteo signal only. NWS alerts and station "
    + "observations are keyword matches, not thresholds — a Thunderstorm or Winter Storm Warning still tags "
    + "storm/snow no matter where these are set.")));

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
    + "make fun cloud timelapses. 60 km/h is roughly 37 mph. Pick `wind` under Burst tags and Event "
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
  sec.appendChild(dep("weather", tuning));

  sec.appendChild(dep("weather", sensitivityGroup({
    title: "Wind detection tuning",
    intro: "Gusty days tag \"wind\", separately from storms. Windy days can make good cloud timelapses; pick "
      + "wind under Burst tags and Event clips to record them.",
    presets: WIND_SENSITIVITY_PRESETS,
    describe: v => `gusts ${v["events.wind_gust_kmh"]} km/h`,
    rows: [
      {path: "events.wind_gust_kmh", row: gustRow},
    ],
  })));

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
  sec.appendChild(dep("weather", snowGroup));

  const fc = groupBox("Forecast tab",
    "The Forecast tab shows storms, wind, snow, and moon events coming up. It only reads "
    + "forecasts — it never changes what gets captured. The thresholds above decide what counts as a "
    + "forecast storm too, so what it predicts matches what actually gets tagged.");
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

function buildVideoSection() {
  const sec = sectionBox("video");

  sec.appendChild(sensitivityGroup({
    title: "Video quality",
    intro: "Resolution and streaming bitrate for every video ReoLapse renders — daily, yearly and event "
      + "videos. Rebuild a video to apply it to one that already exists.",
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

  const daily = groupBox("Daily video");
  daily.appendChild(fieldRow("Frame rate (fps)", "Playback speed of the rendered video, in frames per second. "
    + "Doesn't change how many snapshots are captured — just how quickly they play back. Higher fps means a "
    + "shorter, faster-paced video from the same day's frames.",
    numberField("daily_video.fps", {default: 30})));
  daily.appendChild(fieldRow("Quality (CRF)", "x264's Constant Rate Factor, the main video quality/file-size "
    + "knob: lower numbers mean higher quality and bigger files. It is roughly logarithmic, and higher numbers mean more "
    + "compression artifacts and smaller files. There's no fixed unit; each step up or down roughly halves or "
    + "doubles the file size. 18-23 is the commonly recommended \"visually lossless to very good\" range for "
    + "x264 — 18 looks close to the source but costs more disk, 23 is noticeably more compressed but much "
    + "smaller. This project defaults to 20 as a middle ground. Hardware encoding (Encoder, below) uses "
    + "this number as its quality target too.",
    numberField("daily_video.crf", {default: 20})));
  daily.appendChild(fieldRow("Encode preset", "x264's speed-vs-compression tradeoff during encoding. Slower "
    + "presets (toward veryslow) spend more CPU time finding a smaller file at the same Quality (CRF) above; "
    + "faster presets (toward ultrafast) encode quicker but produce a larger file for the same quality. This "
    + "only affects encode time and file size — not the frame rate or resolution of the result. \"medium\" is "
    + "ffmpeg's own default and a reasonable starting point. Applies to software encoding only: the "
    + "hardware encoder ignores it.",
    selectField("daily_video.preset", X264_PRESETS, {default: "medium"})));
  daily.appendChild(fieldRow("Encoder", "auto uses the GPU when an Intel GPU is available (about 6 times "
    + "faster in testing, at slightly lower quality for the same file size) and falls back to software "
    + "automatically if the GPU cannot encode; software always uses the CPU. Applies to daily, yearly and "
    + "event videos. Encode preset applies to software only.",
    selectField("daily_video.encoder", ["auto", "software"], {default: "auto"})));
  daily.appendChild(fieldRow("Deflicker window", "Number of neighboring frames averaged together to smooth out "
    + "brightness flicker between snapshots. Common with auto-exposure cameras, especially at dawn/dusk or in "
    + "changing cloud cover. Larger windows smooth more but can blur fast lighting changes; 0 disables "
    + "deflickering entirely.",
    numberField("daily_video.deflicker_size", {default: 10})));
  daily.appendChild(fieldRow("Include event frames",
    "While a storm or snow burst is active, capture speeds up to the burst interval. "
    + "Those minutes end up far denser than the rest of the day, so the daily video crawls through them. "
    + "Off (the default) leaves frames captured inside an active burst out of the daily video — "
    + "they still get their own clip on the Events tab, still count toward the yearly video's "
    + "frame archive, and are still on disk. On weaves them into the daily video as before. "
    + "Individual cameras can override this under their Weather events section.",
    checkboxField("daily_video.include_events", {default: false})));
  sec.appendChild(daily);

  // Yearly and event-clip encoding: their own keys and defaults, behind a fold.
  const adv = h("details", {class: "cfg-advanced"},
    h("summary", {text: "Advanced: hardware encoding, frame sizes, yearly and event-clip encoding"}));
  const hardware = groupBox("Hardware encoding and frame sizes");
  hardware.appendChild(fieldRow("VAAPI device", "The render node the hardware encoder uses when Encoder is "
    + "auto. The default is the first GPU. It has to be a device under /dev/dri/.",
    textField("daily_video.vaapi_device", {mono: true, default: "/dev/dri/renderD128"})));
  hardware.appendChild(fieldRow("Max mismatched frames", "A day's frames normally share one size. When some "
    + "are another size (a camera that briefly reported its sub-stream), up to this many are skipped; more "
    + "than this are resized to the day's usual size instead. 0 always resizes. Applies to daily videos and "
    + "event clips.",
    numberField("daily_video.max_mismatched_frames", {default: 360, min: 0, max: 100000})));
  const yearly = groupBox("Yearly video");
  yearly.appendChild(fieldRow("Frame rate (fps)", "Playback speed of the rendered yearly video, in frames per "
    + "second — same idea as Daily video's Frame rate above.", numberField("yearly.fps", {default: 30})));
  yearly.appendChild(fieldRow("Quality (CRF)", "x264 quality for the yearly video, on the same scale as Daily video's "
    + "Quality (CRF) above. Lower is higher quality and bigger file, higher is more compressed and smaller. "
    + "The hardware encoder uses it as its quality target too.",
    numberField("yearly.crf", {default: 20})));
  yearly.appendChild(fieldRow("Encode preset", "x264 encode speed vs. compression for the yearly video — same "
    + "tradeoff as Daily video's Encode preset above (software encoding only; the hardware encoder ignores it).",
    selectField("yearly.preset", X264_PRESETS, {default: "medium"})));
  yearly.appendChild(fieldRow("Mismatched frames", "Archived frames are permanent, so a frame of another size "
    + "than the year's usual one is resized to it by default. Choose drop to leave such frames out of the "
    + "yearly video instead.",
    selectField("yearly.mismatched_resolution", ["resize", "drop"], {default: "resize"})));
  yearly.appendChild(fieldRow("Deflicker window", "Frames averaged to smooth exposure flicker in the yearly "
    + "video — same idea as Daily video's Deflicker window above, just wider by default since exposure varies "
    + "more day-to-day than minute-to-minute.", numberField("yearly.deflicker_size", {default: 15})));
  const clips = groupBox("Event clips");
  clips.appendChild(fieldRow("Frame rate (fps)", "Playback speed of event clips, in frames per second — same "
    + "idea as Daily video's Frame rate.", numberField("events_video.fps", {default: 30})));
  clips.appendChild(fieldRow("Quality (CRF)", "x264 quality for event clips, on the same scale as Daily video's "
    + "Quality (CRF). Lower is higher quality and bigger file, higher is more compressed and smaller. "
    + "The hardware encoder uses it as its quality target too.",
    numberField("events_video.crf", {default: 20})));
  clips.appendChild(fieldRow("Encode preset", "x264 encode speed vs. compression for event clips — same "
    + "tradeoff as Daily video's Encode preset (software encoding only; the hardware encoder ignores it).",
    selectField("events_video.preset", X264_PRESETS, {default: "medium"})));
  clips.appendChild(fieldRow("Deflicker window",
    "Frames averaged to smooth exposure flicker in event clips. Defaults to 0 (off) here specifically because "
    + "deflickering would smooth away lightning flashes in storm clips — turning it on for a tag without that "
    + "concern (e.g. snow) can look better. Per-tag overrides aren't editable in this UI — set "
    + "events_video.deflicker_by_tag directly in config.yaml.",
    numberField("events_video.deflicker_size", {default: 0})));
  adv.append(hardware, yearly, clips);
  sec.appendChild(adv);

  return sec;
}

function buildYearlySection() {
  const sec = sectionBox("yearly");
  sec.appendChild(fieldRow("Start after (days)", "Hold off rendering the yearly video until this many distinct "
    + "days have been archived. A couple of days makes a pointless ~2-second clip, so the default waits until "
    + "there's enough footage to be worth watching. 0 renders as soon as any frames exist. (Building is otherwise "
    + "a weekly job; this just gates it early on.)",
    numberField("yearly.min_days_before_render", {default: 30})));
  sec.appendChild(fieldRow("Archive frames/day", "How many frames per day get pulled aside into a permanent "
    + "archive (separate from the daily snapshots, which get pruned per Storage & retention). This archive is the "
    + "pool the yearly video is selected from, and is never automatically deleted — archive more than you plan "
    + "to render so you can re-tune Video frames/day below later without losing options.",
    numberField("yearly.archive_frames_per_day", {default: 24})));
  sec.appendChild(fieldRow("Video frames/day", "How many of each day's archived frames actually get used in "
    + "the rendered yearly video — must be less than or equal to Archive frames/day above. E.g. 10/day for a "
    + "365-day year at 30fps renders to about a 2-minute video.",
    numberField("yearly.video_frames_per_day", {default: 10})));
  sec.appendChild(fieldRow("Daylight window", "Restricts which hours of the day are eligible for the yearly "
    + "video, as \"HH:MM-HH:MM\" (e.g. \"08:00-16:30\"). That way it doesn't pull dark or IR night frames year-round. "
    + "Empty uses the whole day.",
    textField("yearly.video_window", {placeholder: "08:00-16:30"})));
  return sec;
}

function buildEventsSection() {
  const sec = sectionBox("events");
  sec.appendChild(fieldRow("Tags that get their own clip", "Each night, any contiguous span of frames sharing "
    + "one of these active tags gets rendered into its own short clip. These are separate from the daily/yearly videos, "
    + "e.g. a dedicated video for each storm. Any tag works here, including moon phases and seasons, not "
    + "just weather.",
    tagCheckGroup("events_video.tags", EVENT_TAGS), true));
  // (events_video.min_frames -> min_seconds is migrated once at load: M.migrateConfig.)
  // (events_video.min_frames -> min_seconds is migrated once at load: M.migrateConfig.)
  sec.appendChild(fieldRow("Minimum clip length (seconds)",
    "Every tagged span still gets a clip, even a brief one (e.g. a storm alert that clears in a couple of "
    + "minutes) — but a clip shorter than this gets padded out with extra frames from before/after the event "
    + "so it's never just a blink-and-you-miss-it couple of frames. Converted to a frame count using Frame "
    + "rate (fps) in Video > Advanced.",
    numberField("events_video.min_seconds", {default: 5, min: 0, step: "0.5"})));
  sec.appendChild(fieldRow("Maximum clip length (seconds)",
    "0 = off (default). When set, a longer weather event's clip uses evenly spaced frames from the whole "
    + "event so it fits: an all-day snow event becomes, say, a 60 second clip of the whole day played faster "
    + "and a fraction of the size. Frames the clip skips are deleted with the snapshots after Keep "
    + "snapshots (days). Applies only when a clip is built (the nightly build, or a Rebuild of a day whose "
    + "frames are still on disk); clips already built are never changed. On-demand events are not capped "
    + "here. Use 0 or at least the minimum. Per-tag values aren't editable in this UI: set "
    + "events_video.max_seconds_by_tag directly in config.yaml.",
    numberField("events_video.max_seconds", {default: 0, min: 0, step: "1"})));
  sec.appendChild(fieldRow("Merge gap (minutes)",
    "Two spans of the same tag separated by less than this are rendered as one clip instead of two — a "
    + "storm that briefly drops below threshold and comes right back still gets a single continuous video. "
    + "The same gap also decides which frames are held out of the daily video when Daily video > Include "
    + "event frames is off, so the two always agree on where one event ends and the next begins. Per-tag "
    + "overrides aren't editable in this UI — set events_video.gap_minutes_by_tag directly in config.yaml "
    + "(a hand-set value there survives a save from this page untouched).",
    numberField("events_video.gap_minutes", {default: 20, min: 0})));

  const manual = groupBox("On-demand events & pause",
    "\"On-demand event\" on Home captures at the Burst interval for a chosen number of minutes, with the "
    + "tag you pick, and works even with weather, lunar and season tagging switched off. Pausing a camera "
    + "(Capture health) stops its frames without counting as downtime.");
  manual.appendChild(fieldRow("Default length (minutes)", "What an on-demand event starts with, and what an "
    + "MQTT command without a length uses. Cannot be larger than the maximum.",
    intField("control.manual_event_default_minutes", {default: 30, min: 1, max: 1440})));
  manual.appendChild(fieldRow("Longest event (minutes)", "A longer request is shortened to this, "
    + "whether it comes from the web page or from MQTT. At most 1440 (a day).",
    intField("control.manual_event_max_minutes", {default: 240, min: 1, max: 1440})));
  manual.appendChild(fieldRow("Events at once", "How many on-demand events can run together (a camera can be in only one), "
    + "so a runaway automation cannot pile them up.",
    intField("control.manual_event_max_active", {default: 5, min: 1, max: 50})));
  manual.appendChild(fieldRow("Build a clip for each event", "Each on-demand event with the On-demand tag gets its own "
    + "`manual` clip (events a few minutes apart merge into one, per Merge gap above). Their frames are "
    + "left out of that day's daily video, so turning clips off puts those frames back in it. An event "
    + "with a weather tag always gets a clip.",
    checkboxField("control.manual_event_clip", {default: true})));
  manual.appendChild(fieldRow("Override a camera's Events off", "When you pick a camera by name for an "
    + "on-demand event, it takes part even if its Events setting is off. \"All cameras\" never includes "
    + "a camera with Events off. Turn this off to skip such cameras.",
    checkboxField("control.manual_event_overrides_opt_out", {default: true})));
  manual.appendChild(fieldRow("Pause lasts at most (hours)", "A paused camera resumes by itself after "
    + "this long. 0 means it stays paused until you resume it.",
    intField("control.pause_max_hours", {default: 24, min: 0, max: 720})));
  sec.appendChild(manual);
  return sec;
}

function buildStorageSection() {
  const sec = sectionBox("storage");
  sec.appendChild(fieldRow("Keep snapshots (days)",
    "How long to keep a day's raw snapshot images after its daily video has been built. Once a day's video "
    + "exists, its source frames are just disk space — this prunes them after the given number of days so "
    + "storage doesn't grow forever. 0 keeps every snapshot indefinitely.",
    numberField("storage.keep_snapshots_days", {default: 4})));
  sec.appendChild(fieldRow("Daily video retention (days)", "Deletes a camera's daily video this many days after its date. "
    + "Unlike snapshots, a pruned daily video can't be rebuilt later — by the time it's pruned, its source "
    + "frames are normally already gone too (see Keep snapshots above). 0 keeps every daily video forever.",
    numberField("daily_video.retention_days", {default: 0})));
  sec.appendChild(fieldRow("Yearly video retention (years)",
    "Deletes a camera's rendered yearly video once it's older than this many years. The archived frames it "
    + "was built from (see Archive frames/day under Yearly video) are never deleted by this, so a pruned yearly video can "
    + "always be regenerated later — safe to set low. 0 keeps every yearly video forever.",
    numberField("yearly.retention_years", {default: 0})));
  sec.appendChild(fieldRow("Event clip retention (days)", "Deletes an event clip this many days after the date in its "
    + "filename. 0 keeps every event clip forever.",
    numberField("events_video.retention_days", {default: 0})));
  sec.appendChild(fieldRow("Retry missed daily videos (attempts)",
    "A day with snapshots but no daily video (a build killed for lack of memory, or a full disk) is rebuilt by "
    + "the nightly maintenance, at most this many times (1\u201310). After that it is left for you to rebuild from "
    + "the Capture health tab. A day older than the daily video retention above is not rebuilt: its yearly frames are "
    + "archived instead, so its snapshots can then be pruned.",
    numberField("daily_video.retry_attempts", {default: 3, min: 1, max: 10})));
  sec.appendChild(fieldRow("Retries per night",
    "How many of those retries one maintenance run may start (1\u201310). With night mode each camera's morning "
    + "build runs its own maintenance, so the cap applies to each of them.",
    numberField("daily_video.retry_per_night", {default: 1, min: 1, max: 10})));
  sec.appendChild(fieldRow("Clean up failed builds after (hours)",
    "A build that's killed partway (a reboot, running out of memory, a full disk) leaves its working "
    + "folder behind. That folder is often several GB, and a half-written video is left too. Each build deletes leftovers older "
    + "than this, and never while another build is running. 0 turns the cleanup off.",
    numberField("storage.stale_build_cleanup_hours", {default: 24, min: 0})));
  sec.appendChild(fieldRow("Wait for a running build (minutes)",
    "Only one build runs at a time. Automatic builds (the nightly timers and night-mode builds) wait this "
    + "long for a running build to finish before giving up. A build you start by hand from a terminal "
    + "doesn't wait unless you pass --wait.",
    numberField("storage.build_lock_wait_minutes", {default: 360, min: 1, max: 1440})));
  sec.appendChild(fieldRow("Keep build history (days)",
    "How long the build history is kept: the Builds panel on Home and the \"Build failed\" cards in Videos "
    + "read it (7\u20133650). Older lines are hidden as soon as you save and dropped from the file at the "
    + "next build.",
    numberField("storage.build_history_days", {default: 90, min: 7, max: 3650})));
  sec.appendChild(spriteDetailRow());
  sec.appendChild(spriteRedoRow());
  return sec;
}

// storage.sprite_detail (G13a). The cost is always visible under the select, not
// folded away: it is the reason to choose Fast.
const SPRITE_DETAIL_HINT = "Exact decodes every frame: about 2 min per long daily video on a 2-core host, "
  + "vs about 4 s with Fast. Applies to videos built from now on; use Redo to remake existing previews.";
function spriteDetailRow() {
  const row = fieldRow("Hover-preview detail", "",
    labelledSelectField("storage.sprite_detail",
      [["fast", "Fast (keyframes)"], ["exact", "Exact (every frame)"]], {default: "fast"}));
  row.querySelector(".field-body .field").append(h("p", {class: "help cfg-sprite-hint", text: SPRITE_DETAIL_HINT}));
  return row;
}

// G13b: remake the hover preview of every existing video, now or tonight.
function spriteRedoBody(count) {
  const what = count ? `all ${count} videos` : "all videos";
  return [`Remakes the hover preview of ${what} with the current detail setting, and makes any missing poster. Measured on a 2-core host: `
    + "about 30 min for 311 videos with Fast; Exact can take hours.",
    "It uses the saved setting, so save any change to the detail setting first."];
}
function spriteRedoRow() {
  const queued = !!(state.spriteRedo && state.spriteRedo.queued);
  const count = state.videosLoaded ? state.videos.length : 0;
  const now = h("button", {type: "button", class: "button is-small", text: "Redo previews now"});
  const tonight = h("button", {type: "button", class: "button is-small", text: "Redo tonight"});
  const cancel = queued ? h("button", {type: "button", class: "button is-small", text: "Cancel"}) : null;
  const status = queued ? h("p", {class: "help", text: "Preview redo queued for tonight"}) : null;
  now.onclick = async () => {
    if (!await confirmDialog({title: "Remake all previews now?", body: spriteRedoBody(count),
                              confirmLabel: "Redo previews now", trigger: now})) return;
    await startBuild("", null, now, "thumbs");
  };
  tonight.onclick = async () => {
    if (!await confirmDialog({title: "Remake all previews tonight?", body: spriteRedoBody(count),
                              confirmLabel: "Redo tonight", trigger: tonight})) return;
    await changeSpriteRedo("POST", tonight);
  };
  if (cancel) cancel.onclick = () => changeSpriteRedo("DELETE", cancel);
  const control = h("div", {class: "cfg-redo"},
    h("div", {class: "buttons"}, now, tonight, cancel), status);
  return fieldRow("Remake existing previews", "", control, true);
}
async function changeSpriteRedo(method, btn) {
  btn.disabled = true;
  let res, data;
  try {
    res = await fetch("/api/sprite-redo", {method, headers: {"Content-Type": "application/json"},
                                           body: method === "POST" ? "{}" : undefined});
    data = await res.json().catch(() => ({}));
  } catch (e) {
    btn.disabled = false;
    toast("error", "Could not reach the server.");
    return;
  }
  btn.disabled = false;
  if (res.status === 401) {
    toast("error", "This needs the Config-page passcode — sign in again.");
    return;
  }
  if (!res.ok || data.error) {
    toast("error", data.error || "The request failed.");
    return;
  }
  state.spriteRedo = data;
  toast("success", data.queued ? "Preview redo queued for tonight." : "Queued preview redo cancelled.");
  if (state.type === "config" && state.configSection === "storage") renderConfigSection();
}

function buildWebSection() {
  const sec = sectionBox("web");
  sec.appendChild(buildAccessGroup());

  // RL-25: no Config control for webapp.autoplay. The gallery never autoplays on
  // opening; the key, its validation and M.shouldAutoplay stay for later use.

  const lim = key => (state.webappLimits || {})[key] || {};
  const range = key => {
    const l = lim(key);
    return l.min != null && l.max != null ? `${l.min}\u2013${l.max}` : "";
  };

  const signin = groupBox("Sign-in", "Only used when a Config passcode is set.");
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
  const summary = h("p", {class: "help cfg-gap"});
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

  const home = groupBox("Home dashboard", "When the Home page raises a \"Needs attention\" banner. "
    + "Applies as soon as you save; an open Home picks it up within a minute.");
  home.appendChild(fieldRow("Camera offline after (missed intervals)", `A camera that should be capturing counts `
    + `as offline once it has missed this many capture intervals in a row (${range("attention_offline_intervals")}).`,
    intField("webapp.attention_offline_intervals", lim("attention_offline_intervals"))));
  home.appendChild(fieldRow("Capture gap flagged after (minutes)", `A gap in today's captures this long is `
    + `flagged (${range("attention_gap_minutes")}).`,
    intField("webapp.attention_gap_minutes", lim("attention_gap_minutes"))));
  home.appendChild(fieldRow("Disk full banner at (%)", `The disk-full banner appears at this percentage `
    + `of disk used (${range("attention_disk_pct")}).`,
    intField("webapp.attention_disk_pct", lim("attention_disk_pct"))));
  home.appendChild(fieldRow("Disk warning at (%)", `The Disk tile turns to a warning at this percentage; `
    + `keep it below the banner level (${range("attention_disk_warn_pct")}).`,
    intField("webapp.attention_disk_warn_pct", lim("attention_disk_warn_pct"))));
  home.appendChild(fieldRow("Disk counts as full at (MB free)", `Free space at or below this many megabytes counts as `
    + `a full disk: cameras that stop saving then read "Can't save", not "Offline" (${range("attention_disk_full_mb")}).`,
    intField("webapp.attention_disk_full_mb", lim("attention_disk_full_mb"))));
  home.appendChild(fieldRow("Heavy-day warning (% of the heaviest day)", `Warn when the free space is below this `
    + `percentage of what the heaviest of the last 14 complete days added (${range("attention_heavy_day_pct")}). `
    + "Zero turns the warning off.",
    intField("webapp.attention_heavy_day_pct", lim("attention_heavy_day_pct"))));
  sec.appendChild(home);

  const news = groupBox("What's new banner", "Shown in the header after ReoLapse is upgraded. "
    + "Applies as soon as you save.");
  news.appendChild(fieldRow("Show for (days)", `How long the banner stays after an upgrade; `
    + `0 never shows it (${range("whats_new_days")}).`,
    intField("webapp.whats_new_days", lim("whats_new_days"))));
  sec.appendChild(news);

  const server = groupBox("Server");
  server.appendChild(fieldRow("Host", "Network interface this web UI listens on. 0.0.0.0 listens on every "
    + "interface, making it reachable from other devices on your network — use 127.0.0.1 to restrict it to "
    + "this machine only.",
    textField("webapp.host", {mono: true, default: "0.0.0.0"})));
  server.appendChild(fieldRow("Port", "TCP port this web UI listens on.", numberField("webapp.port", {default: 8080})));
  server.appendChild(fieldRow("Workers", `Gunicorn worker processes (${range("workers")}). `
    + "On Docker, restart the web container instead of using Restart services below.",
    intField("webapp.workers", lim("workers"))));
  server.appendChild(fieldRow("Threads per worker", `Requests each worker handles at once `
    + `(${range("threads")}).`,
    intField("webapp.threads", lim("threads"))));
  sec.appendChild(server);

  const swatchGroup = h("div", {class: "swatch-radio"});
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
  sec.appendChild(fieldRow("Accent color", null, swatchGroup, true));

  sec.appendChild(explain("Accent color changes as soon as you save. Sign-in settings apply as soon "
    + "as you save (session length, to new sign-ins).", "cfg-gap"));

  return sec;
}

function buildHomeAssistantSection() {
  const sec = sectionBox("homeassistant");
  sec.appendChild(explain("Publishing runs in the capture service, so the entities show as unavailable "
    + "while capture is down."));
  sec.appendChild(fieldRow("Publish to Home Assistant", "Publishes camera, burst, build, disk and "
    + "update status to an MQTT broker using Home Assistant discovery. Read-only: Home Assistant can't "
    + "control ReoLapse.",
    checkboxField("mqtt.enabled", {default: false})));
  sec.appendChild(dep("mqtt", fieldRow("Broker host", "Hostname or IP of the MQTT broker, e.g. your Home Assistant "
    + "machine's IP for the Mosquitto add-on. Not `core-mosquitto`: that name only works "
    + "inside Home Assistant.", textField("mqtt.host", {mono: true, default: "", placeholder: "192.168.1.20"}))));
  sec.appendChild(dep("mqtt", fieldRow("Broker port", "1883 is the usual plain port, 8883 for TLS.",
    numberField("mqtt.port", {default: 1883, min: 1, max: 65535}))));
  sec.appendChild(dep("mqtt", fieldRow("Username", "Leave blank if the broker needs no login.",
    textField("mqtt.username", {mono: true, default: ""}))));
  sec.appendChild(dep("mqtt", fieldRow("Password", "Never stored here: pick the `.env` variable that holds "
    + "it (e.g. `MQTT_PASSWORD`). Home Assistant's Mosquitto add-on needs one: it logs "
    + "clients in as a Home Assistant user.",
    passwordField("mqtt.password", {vars: state.mqttPasswordVars, placeholder: "MQTT_PASSWORD",
                                    allowNone: true}), true)));
  sec.appendChild(dep("mqtt", fieldRow("Use TLS", "Encrypt the connection and verify the broker's certificate. "
    + "There is deliberately no option to skip verification.",
    checkboxField("mqtt.tls", {default: false}))));
  sec.appendChild(dep("mqttTls", fieldRow("CA certificate path", "Only for a broker with a self-signed certificate: the path "
    + "to its CA file on this machine. Blank uses the system's CAs.",
    textField("mqtt.tls_ca", {mono: true, default: ""}))));
  sec.appendChild(dep("mqtt", fieldRow("Node ID", "Namespace for topics and entity ids (a-z, 0-9, _ and -). Change it "
    + "only to run a second ReoLapse instance against the same broker.",
    textField("mqtt.node_id", {mono: true, default: "reolapse"}))));
  sec.appendChild(dep("mqtt", fieldRow("Discovery prefix", "Must match Home Assistant's MQTT discovery prefix "
    + "(almost always `homeassistant`).",
    textField("mqtt.discovery_prefix", {mono: true, default: "homeassistant"}))));
  sec.appendChild(dep("mqtt", fieldRow("Web UI address", "How Home Assistant reaches this web UI, e.g. "
    + "http://192.168.1.20:8080. Enables the latest-frame images and the video links in events.",
    textField("mqtt.base_url", {mono: true, default: "", placeholder: "http://192.168.1.20:8080"}))));
  sec.appendChild(dep("mqtt", fieldRow("Publish interval (seconds)", "How often state is checked and changes published. "
    + "Minimum 10.", numberField("mqtt.publish_interval_seconds", {default: 30, min: 10}))));
  sec.appendChild(dep("mqtt", fieldRow("Accept commands from MQTT", "Off by default. **When on, anything that "
    + "can publish to your broker on `reolapse/<node>/cmd/...` can start an on-demand event, pause a camera or "
    + "start today's build.** Home Assistant then gets a pause switch per camera, Start, Stop and Build "
    + "buttons. The broker's own logins and ACLs are the protection; see the Security page of the wiki "
    + "before turning this on.",
    checkboxField("mqtt.commands_enabled", {default: false}))));
  sec.appendChild(dep("mqtt", fieldRow("Commands per minute", "Messages handled per minute; the rest are "
    + "dropped. Retained messages are always ignored.",
    intField("mqtt.command_rate_per_minute", {default: 20, min: 1, max: 600}))));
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
// returns a .cfg-subsection: heading, intro (a hint with a fold), <input type="range">, a caption
// line, then the raw rows.
function sensitivityGroup(opts) {
  const box = groupBox(opts.title, opts.intro);
  // The same quiet tag a field row gets, on the heading, when every number the
  // slider writes applies at the same time.
  const whens = Object.keys(opts.presets[0].values).map(p => M.appliesTag(p));
  if (whens[0] && whens.every(w => w && w.kind === whens[0].kind)) {
    box.querySelector("h3").append(h("span", {class: `apply-tag is-${whens[0].kind}`,
                                              title: whens[0].title, text: whens[0].text}));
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
  slider.setAttribute("aria-label", opts.title);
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


// ---------------------------------------------------------------------
// Home (RL-24)
// ---------------------------------------------------------------------
// Every panel draws from the shared APIs as its own data arrives: a placeholder
// while it waits, a short neutral line with Retry if its request fails, never a
// page-wide spinner. All text from the server (camera names, labels, reasons) is
// set through h()/textContent.
const HOME_SOURCES = {
  today: "/api/availability?days=1",       // status, last frame, today's counts (polled)
  history: "/api/availability?days=14",    // the 14-day strips (once per load)
  storage: "/api/storage",                 // polled: the disk numbers are read live
  status: "/api/build-status",             // polled
  builds: "/api/builds?days=7",            // polled
  forecast: "/api/forecast",               // once per load
  control: "/api/control",                 // manual events + paused cameras (polled)
};
// Which panels repaint when a source changes.
const HOME_PANELS = {
  today: ["banner", "tiles", "cams"], history: ["cams"], storage: ["banner", "tiles", "storage"],
  status: ["banner", "tiles"], builds: ["tiles", "builds", "nights"], forecast: ["coming"],
  videos: ["builds", "cams"], control: ["record", "cams"],
};
const HOME_TILE_SOURCES = {cameras: ["today"], captured: ["today"], disk: ["storage"], builds: ["builds"]};
const HOME_SOURCE_NAMES = {today: "camera status", history: "the 14-day history", storage: "storage",
  status: "build status", builds: "builds", forecast: "the forecast", videos: "the video list",
  control: "on-demand events"};

const HOME = {root: null, gen: 0, data: {}, errors: {}, panels: {}, cards: {}, tiles: {},
              timer: null, lastPoll: 0};

function homeMounted() { return !!(HOME.root && HOME.root.isConnected); }

// "ready" | "loading" | "error" for the sources a panel needs.
function homeStatus(keys) {
  if (keys.some(k => !HOME.data[k] && HOME.errors[k])) return "error";
  if (keys.some(k => !HOME.data[k])) return "loading";
  return "ready";
}

async function homeFetch(key) {
  const gen = HOME.gen;
  try {
    const res = await fetch(HOME_SOURCES[key]);
    const data = await res.json();
    if (!res.ok || !data || data.error) throw new Error("request failed");
    if (gen !== HOME.gen) return;
    HOME.data[key] = data;
    delete HOME.errors[key];
  } catch (e) {
    if (gen !== HOME.gen) return;
    HOME.errors[key] = true;      // an earlier answer, if any, stays on screen
  }
  homePaint(key);
}

function homePaint(key) {
  if (!homeMounted()) return;
  HOME_PANELS[key].forEach(panel => HOME_RENDER[panel]());
}

function homeRetry(keys) {
  keys.forEach(k => {
    if (HOME.data[k] || !HOME.errors[k]) return;
    delete HOME.errors[k];
    homePaint(k);                 // back to the placeholder while it reloads
    if (k === "videos") load().catch(homeVideosFailed);
    else homeFetch(k);
  });
}

function homeVideosChanged() {
  if (!homeMounted()) return;
  HOME.data.videos = {videos: state.videos};
  delete HOME.errors.videos;
  homePaint("videos");
}
function homeVideosFailed() {
  if (!state.videosLoaded && homeMounted()) { HOME.errors.videos = true; homePaint("videos"); }
}

// What changes minute to minute: the cheap, current numbers. The 14-day history
// and forecast are not re-read until the page is opened again; storage is (the
// disk figures are live, so a filling disk shows up here without a reload).
function homePoll() {
  if (!homeMounted()) return;
  HOME.lastPoll = Date.now();
  ["today", "status", "builds", "control", "storage"].forEach(homeFetch);
}
function homeTick() {
  if (!homeMounted()) { clearInterval(HOME.timer); HOME.timer = null; return; }
  if (document.visibilityState === "visible") homePoll();
}
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && homeMounted()
      && Date.now() - HOME.lastPoll >= M.HOME_POLL_MS) homePoll();
});

function skel(...classes) { return h("div", {class: ["skel", ...classes].join(" ")}); }

function homeError(keys, what) {
  const retry = h("button", {type: "button", class: "button is-small is-text", text: "Retry"});
  retry.onclick = () => homeRetry(keys);
  return h("div", {class: "home-error", role: "status"},
    h("span", {text: `Couldn't load ${what || keys.map(k => HOME_SOURCE_NAMES[k]).join(" and ")}.`}), retry);
}

function homePanel(id, title, link, linkLabel) {
  const head = h("div", {class: "home-panel-head"}, h("h3", {class: "home-panel-title", text: title}));
  if (link) {
    const a = h("a", {href: "#", class: "home-panel-link", text: linkLabel});
    a.onclick = e => { e.preventDefault(); homeGo(link); };
    head.append(a);
  }
  const body = h("div", {class: "home-panel-body"});
  const el = h("section", {class: "home-panel", id}, head, body);
  return {el, body};
}

// Home -> another view. Config needs no guard here: Home has no unsaved edits.
function homeGo(type) {
  state.type = type;
  if (type === "config") state.before = "home";
  syncNav();
  refresh();
}

// Home -> the Videos view with a camera and type chosen; with a label, that video
// opens in the player and plays (Home's Play and card links are deliberate choices).
function homeOpenVideo(type, camera, label) {
  state.type = "videos";
  G.filters = Object.assign({}, M.DEFAULT_VIDEO_FILTERS,
    {type, camera: camera && state.cameras.includes(camera) ? camera : ""});
  G.want = label && state.videos.some(v => sameVideo(v, {camera, type, label}))
    ? {key: {camera, type, label}, play: true} : null;
  syncNav();
  refresh();
}

// The Home thresholds (webapp.attention_*) from the same answer; model.js
// validates every value and falls back to its default per key.
function homeAttention() {
  return (HOME.data.today || {}).attention;
}

// Camera + cards data from the "today" answer: [{name, latest, today}].
function homeCameras() {
  const today = HOME.data.today;
  if (!today) return null;
  const row = (today.days && today.days[0] && today.days[0].cameras) || [];
  // The days list keeps the config order; the `latest` object is sorted by name.
  const names = row.length ? row.map(c => c.camera) : Object.keys(today.latest || {});
  return names.map(name => ({
    name, latest: (today.latest || {})[name], today: row.find(c => c.camera === name) || {}}));
}

// POST to a /api/control route. Resolves {ok, status, data}; a network failure
// reads as status 0 so callers need one failure path.
async function controlPost(url, body) {
  try {
    const res = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"},
                                  body: JSON.stringify(body || {})});
    const data = await res.json().catch(() => ({}));
    return {ok: res.ok, status: res.status, data};
  } catch (e) {
    return {ok: false, status: 0, data: {}};
  }
}

// What a refused control request says, as one sentence for a toast.
function controlRefusal(r, what) {
  if (r.status === 401) return `${what} needs the Config-page passcode.`;
  if (r.status === 0) return `Could not reach the server to ${what.toLowerCase()}.`;
  return (r.data && r.data.error) || `Could not ${what.toLowerCase()}.`;
}

// Home's "On-demand event" panel. Built once and kept across polls, so a half-typed
// note survives the 60 s refresh; only the list of running events repaints.
function buildRecordPanel() {
  const cameraSel = h("select", {"aria-label": "Camera for the event"});
  const tagSel = h("select", {"aria-label": "Event tag"});
  const minutes = h("input", {class: "input is-small rec-minutes", type: "text", inputmode: "numeric",
    maxlength: "4", "aria-label": "Minutes for the event"});
  const note = h("input", {class: "input is-small", type: "text", maxlength: "60",
    placeholder: "Note (optional)", "aria-label": "Note for this event"});
  const quick = h("div", {class: "rec-quick", role: "group", "aria-label": "Duration in minutes"});
  const start = h("button", {type: "button", class: "button is-small", text: "Start"});
  const message = h("div", {class: "rec-message", role: "status"});
  const pass = h("input", {class: "input is-small", type: "password", placeholder: "Passcode",
    "aria-label": "Config passcode"});
  const unlock = h("button", {type: "button", class: "button is-small", text: "Unlock"});
  const passRow = h("div", {class: "rec-pass", hidden: true},
    h("span", {class: "rec-pass-text", text: "Starting an event needs the Config-page passcode."}), pass, unlock);
  const running = h("div", {class: "rec-running"});
  const form = h("div", {class: "rec-form"},
    h("div", {class: "rec-row"}, selectWrap(cameraSel), selectWrap(tagSel), quick,
      h("span", {class: "rec-unit"}, minutes, h("span", {text: " min"}))),
    h("div", {class: "rec-row"}, note, start),
    passRow, message);
  const el = h("div", {class: "rec-panel"}, running, form);
  const panel = {el, cameraSel, tagSel, minutes, quick, running, message, passRow, max: 240, built: null, retry: null};

  const say = (text, bad) => { message.textContent = text || ""; message.dataset.tone = bad ? "danger" : "neutral"; };
  const submit = async () => {
    const n = M.parseManualMinutes(minutes.value, panel.max);
    if (n === null) { say(`Enter whole minutes from 1 to ${panel.max}.`, true); return; }
    start.disabled = true;
    const r = await controlPost("/api/control/event",
      {minutes: n, cameras: cameraSel.value ? [cameraSel.value] : "all", reason: note.value,
       tag: tagSel.value || "manual"});
    start.disabled = false;
    if (r.status === 401) { passRow.hidden = false; panel.retry = submit; pass.focus(); say(""); return; }
    if (!r.ok) { say(controlRefusal(r, "Start the event"), true); return; }
    passRow.hidden = true;
    note.value = "";
    say(M.eventStartedMessage(r.data, panel.max));
    homeFetch("control");
    setTimeout(() => { if (homeMounted()) homeFetch("control"); }, 7000);
  };
  start.onclick = submit;
  unlock.onclick = async () => {
    unlock.disabled = true;
    try {
      const res = await fetch("/api/auth", {method: "POST", headers: {"Content-Type": "application/json"},
                                            body: JSON.stringify({passcode: pass.value})});
      if (res.ok) { pass.value = ""; passRow.hidden = true; if (panel.retry) panel.retry(); }
      else say("Incorrect passcode.", true);
    } catch (e) { say("Could not check the passcode.", true); }
    unlock.disabled = false;
  };
  pass.addEventListener("keydown", e => { if (e.key === "Enter") unlock.click(); });
  panel.say = say;
  return panel;
}

function paintRecordPanel(panel, ctl) {
  const conf = ctl.settings || {};
  panel.max = conf.max_minutes || 240;
  const key = JSON.stringify([ctl.cameras, panel.max, conf.default_minutes, ctl.event_tags]);
  if (panel.built !== key) {                    // camera list or limits changed: rebuild the controls
    panel.built = key;
    const current = panel.cameraSel.value;
    panel.cameraSel.replaceChildren(h("option", {value: "", text: "All cameras"}),
      ...(ctl.cameras || []).map(c => {
        const off = !c.events_enabled;
        const locked = off && !conf.overrides_opt_out;
        return h("option", {value: c.name, disabled: locked,
          text: !off ? c.name : locked ? `${c.name} (events off)` : `${c.name} (events off, named only)`});
      }));
    panel.cameraSel.value = current;
    const chosenTag = panel.tagSel.value;
    panel.tagSel.replaceChildren(...M.eventTagOptions(ctl.event_tags).map(o =>
      h("option", {value: o.value, text: o.label})));
    panel.tagSel.value = chosenTag || "manual";
    if (!panel.minutes.value) panel.minutes.value = String(conf.default_minutes || 30);
    panel.quick.replaceChildren(...M.manualDurations(panel.max).map(m => {
      const b = h("button", {type: "button", class: "button is-small", text: String(m)});
      b.onclick = () => { panel.minutes.value = String(m); };
      return b;
    }));
  }
  const now = ctl.now || Math.floor(Date.now() / 1000);
  const events = ctl.events || [];
  const line = M.manualLine(events);
  panel.running.replaceChildren(...(line ? [h("div", {class: "rec-line", text: "Running"}),
      h("div", {class: "rec-line", text: line})] : []),
    ...events.map(e => {
      const stop = h("button", {type: "button", class: "button is-small", text: "Stop"});
      stop.onclick = async () => {
        stop.disabled = true;
        const r = await controlPost("/api/control/event/stop", {id: e.id});
        stop.disabled = false;
        if (r.status === 401) { panel.passRow.hidden = false; panel.retry = () => stop.click(); return; }
        if (!r.ok && r.status !== 404) { panel.say(controlRefusal(r, "Stop the event"), true); return; }
        homeFetch("control");
      };
      return h("div", {class: "rec-event"},
        h("span", {class: "rec-event-text"},
          h("strong", {class: "mono", text: M.manualEventCameras(e)}),
          h("span", {text: ` \u00b7 ${M.tagTitle(e.tag || "manual")} \u00b7 ${M.manualEventState(e)} \u00b7 ${M.minutesLeft(e, now)} min left`
            + (e.reason ? ` \u00b7 ${e.reason}` : "")})),
        stop);
    }));
}

const HOME_RENDER = {
  record() {
    const box = HOME.panels.record;
    const status = homeStatus(["control"]);
    if (status === "loading") { box.replaceChildren(skel("skel-line"), skel("skel-line")); HOME.rec = null; return; }
    if (status === "error") { box.replaceChildren(homeError(["control"])); HOME.rec = null; return; }
    if (!HOME.rec || !HOME.rec.el.isConnected) { HOME.rec = buildRecordPanel(); box.replaceChildren(HOME.rec.el); }
    paintRecordPanel(HOME.rec, HOME.data.control);
  },

  banner() {
    const box = HOME.panels.banner;
    const items = M.attentionItems({cameras: homeCameras() || [], storage: HOME.data.storage,
                                    buildStatus: HOME.data.status, attention: homeAttention()});
    if (!items.length) { box.replaceChildren(); box.hidden = true; return; }
    const worst = items[0];
    const act = h("button", {type: "button", class: "button is-small", text:
      worst.action === "storage" ? "Open Storage" : worst.action === "build-failure" ? "Details" : "Open Capture health"});
    act.onclick = () => {
      if (worst.action === "build-failure") {
        const last = (HOME.data.status || {}).last;
        showBuildFailure(last && Object.assign({}, last), {readOnly: true, trigger: act});
      } else homeGo(worst.action);
    };
    box.className = `home-attention is-${worst.severity}`;
    box.replaceChildren(
      h("span", {class: "home-attention-dot", "aria-hidden": "true"}),
      h("span", {class: "home-attention-text"},
        h("strong", {text: worst.text}),
        items.length > 1 ? h("span", {class: "home-attention-more", text: ` and ${items.length - 1} more`}) : null),
      act);
    box.hidden = false;
  },

  tiles() {
    const grid = HOME.panels.tiles;
    const cams = homeCameras();
    const tiles = M.homeTiles({cameras: cams, storage: HOME.data.storage, builds: HOME.data.builds,
                                attention: homeAttention()});
    tiles.forEach(t => {
      let tile = HOME.tiles[t.key];
      if (!tile) {
        const refs = {label: h("div", {class: "tile-label"}), value: h("div", {class: "tile-value"}),
          fill: h("span", {class: "tile-fill"}), sub: h("div", {class: "tile-sub"})};
        refs.el = h("div", {class: "home-tile"}, refs.label, refs.value,
          h("div", {class: "tile-bar", "aria-hidden": "true"}, refs.fill), refs.sub);
        grid.append(refs.el);
        tile = HOME.tiles[t.key] = refs;
      }
      tile.label.textContent = t.label;
      const status = t.value === null ? homeStatus(HOME_TILE_SOURCES[t.key]) : "ready";
      tile.el.dataset.state = status;
      tile.el.dataset.tone = t.tone || "neutral";
      if (status === "loading") {
        tile.value.replaceChildren(skel("skel-value"));
        tile.sub.replaceChildren(skel("skel-line"));
        tile.fill.style.width = "0%";
      } else if (status === "error") {
        const retry = h("button", {type: "button", class: "button is-small is-text", text: "Retry"});
        retry.onclick = () => homeRetry(HOME_TILE_SOURCES[t.key]);
        tile.value.textContent = "—";
        tile.sub.replaceChildren("Couldn't load. ", retry);
        tile.fill.style.width = "0%";
      } else {
        tile.value.textContent = t.value;
        tile.sub.textContent = t.sub || "";
        tile.fill.style.width = (t.pct == null ? 0 : Math.max(0, Math.min(100, t.pct))) + "%";
      }
    });
  },

  cams() {
    const box = HOME.panels.cams;
    const status = homeStatus(["today"]);
    if (status === "loading") {
      if (!box.querySelector(".cam-card")) {
        box.replaceChildren(h("div", {class: "cam-grid"}, ...[0, 1, 2].map(() =>
          h("div", {class: "cam-card"}, skel("skel-frame"), skel("skel-line"), skel("skel-line")))));
      }
      return;
    }
    if (status === "error") { HOME.cards = {}; box.replaceChildren(homeError(["today"], "the cameras")); return; }
    const cams = homeCameras();
    let grid = box.querySelector(".cam-grid[data-live]");
    if (!grid) {
      HOME.cards = {};
      grid = h("div", {class: "cam-grid", "data-live": "1"});
      box.replaceChildren(grid);
    }
    if (!cams.length) {
      grid.replaceChildren(h("div", {class: "home-empty", text: "No cameras are configured yet."}));
      HOME.cards = {};
      return;
    }
    grid.querySelectorAll(".home-empty").forEach(e => e.remove());
    Object.keys(HOME.cards).forEach(name => {
      if (!cams.some(c => c.name === name)) { HOME.cards[name].el.remove(); delete HOME.cards[name]; }
    });
    cams.forEach(c => {
      let card = HOME.cards[c.name];
      if (!card) { card = HOME.cards[c.name] = makeCamCard(c.name); grid.append(card.el); }
      updateCamCard(card, c);
    });
  },

  builds() {
    const body = HOME.panels.builds;
    const status = homeStatus(["builds", "videos"]);
    if (status === "loading") { body.replaceChildren(skel("skel-line"), skel("skel-line"), skel("skel-line")); return; }
    if (status === "error") { body.replaceChildren(homeError(["builds", "videos"])); return; }
    const hist = HOME.data.builds;
    const rows = M.buildRows(state.videos, hist.builds, 6);
    if (!rows.length) {
      body.replaceChildren(h("div", {class: "home-empty", text: hist.recorded
        ? "No videos yet." : "No builds recorded since this version was installed, and no videos yet."}));
      return;
    }
    const now = Date.now();
    const num = text => h("td", {class: "num", text});
    const trs = rows.map(r => {
      if (r.kind === "failed") {
        const b = r.build;
        const details = h("button", {type: "button", class: "button is-small", text: "Details"});
        details.onclick = () => showBuildFailure(Object.assign({}, b), {readOnly: true, trigger: details});
        const cams = (b.cameras || []).length === 1 ? b.cameras[0]
          : `${(b.cameras || []).length || "All"} cameras`;
        return h("tr", {class: "is-failed"},
          h("td", {class: "mono", text: cams}),
          h("td", null, h("span", {class: "type-chip is-danger", text: "Failed"}),
            h("span", {class: "build-label", text: ` ${b.kind} ${b.label}`})),
          num("—"), num("—"), h("td", {text: M.builtLabel(r.at, now)}),
          h("td", {class: "num"}, details));
      }
      const v = r.video;
      const play = h("button", {type: "button", class: "button is-small", text: "Play"});
      play.onclick = () => homeOpenVideo(v.type, v.camera, v.label);
      const shown = (v.type === "events" && M.formatEventLabel(v.label)) || v.label;
      return h("tr", null,
        h("td", {class: "mono", text: v.camera}),
        h("td", null, h("span", {class: "type-chip", text: v.type[0].toUpperCase() + v.type.slice(1)}),
          h("span", {class: "build-label", text: ` ${shown}`})),
        num(M.lengthLabel(v.duration_s)), num(`${v.size_mb} MB`),
        h("td", {text: M.builtLabel(r.at, now)}), h("td", {class: "num"}, play));
    });
    body.replaceChildren(h("div", {class: "table-scroll"}, h("table", {class: "stat-table home-table"},
      h("thead", null, h("tr", null, ["Camera", "Video", "Length", "Size", "Built", ""].map((t, i) =>
        h("th", {class: i >= 2 && i <= 3 ? "num" : null, text: t})))),
      h("tbody", null, trs))));
  },

  coming() {
    const body = HOME.panels.coming;
    const status = homeStatus(["forecast"]);
    if (status === "loading") { body.replaceChildren(skel("skel-line"), skel("skel-line"), skel("skel-line")); return; }
    if (status === "error") { body.replaceChildren(homeError(["forecast"])); return; }
    const data = HOME.data.forecast;
    const kids = [];
    if (data.stale) {
      kids.push(h("div", {class: "home-note", text:
        `The weather services aren't responding; this is about ${data.stale_minutes} minutes old.`}));
    }
    const days = M.noteworthyDays(data.days, 4);
    if (days.length) {
      kids.push(h("ul", {class: "home-days"}, days.map(day => {
        const label = fcDayLabel(day.date, day.lead_days);
        return h("li", null,
          h("div", {class: "home-day-head"}, fcDateEl(label), h("span", {class: "fc-when", text: label.when})),
          h("div", {class: "fc-chips"}, day.events.map(fcChip)));
      })));
    } else {
      kids.push(h("div", {class: "home-empty", text: (data.days || []).length
        ? `Nothing noteworthy in the next ${data.days.length} days.` : "No forecast days."}));
    }
    if (data.next_season) {
      const [y, m, d] = data.next_season.date.split("-").map(Number);
      kids.push(h("div", {class: "home-fact"}, h("span", {class: "fact-label", text: data.next_season.name}),
        h("span", {text: `${MONTH_NAMES[m - 1]} ${d}`
          + (data.next_season.days_away ? ` · in ${data.next_season.days_away} days` : " · today")})));
    }
    const when = M.nextBuildLabel(data.schedule);
    if (when) kids.push(h("div", {class: "home-fact"}, h("span", {class: "fact-label", text: "Next daily build"}), h("span", {text: when})));
    if (data.schedule) {
      kids.push(h("div", {class: "home-fact"}, h("span", {class: "fact-label", text: "Event clips"}),
        h("span", {text: data.schedule.event_clips ? "On" : "Off"})));
    }
    body.replaceChildren(...kids);
  },

  nights() {
    const body = HOME.panels.nights;
    const status = homeStatus(["builds"]);
    if (status === "loading") { body.replaceChildren(skel("skel-line"), skel("skel-line"), skel("skel-line")); return; }
    if (status === "error") { body.replaceChildren(homeError(["builds"], "the build nights")); return; }
    const rows = M.nightRows(HOME.data.builds.nights);
    if (!rows.length) {
      body.replaceChildren(h("div", {class: "home-empty", text: "No nightly builds recorded yet."}));
      return;
    }
    const items = rows.map(r => {
      const fill = h("span", {class: `night-fill is-${r.status}`});
      fill.style.width = r.pct + "%";           // the CSSOM, as the storage bar does: allowed under style-src 'self'
      let badge;
      if (r.status === "failed") {
        badge = h("button", {type: "button", class: "type-chip is-danger night-chip", text: r.statusLabel});
        badge.onclick = () => showBuildFailure(
          {kind: "daily", label: r.date, ok: false, reason: r.reason, seconds: r.seconds},
          {readOnly: true, dated: true, trigger: badge});
      } else {
        badge = h("span", {class: `type-chip night-status is-${r.status}`, text: r.statusLabel,
                           title: r.status === "ok" ? "Built" : "No outcome recorded for this night"});
      }
      const notes = [r.reason ? h("div", {class: "night-note is-failed", text: r.reason}) : null,
                     r.encoderLabel ? h("div", {class: "night-note", text: r.encoderLabel}) : null]
        .concat(r.retries.map(t => h("div", {class: `night-note${t.ok ? "" : " is-failed"}`, text: t.text})))
        .filter(Boolean);
      return h("li", {class: "night-row"},
        h("span", {class: "night-date", text: r.dateLabel}),
        h("span", {class: "night-bar", "aria-hidden": "true"}, fill),
        h("span", {class: "night-dur", text: r.duration}),
        badge,
        notes.length ? h("div", {class: "night-notes"}, notes) : null);
    });
    body.replaceChildren(h("ol", {class: "night-list"}, items));
  },

  storage() {
    const body = HOME.panels.storage;
    const status = homeStatus(["storage"]);
    if (status === "loading") { body.replaceChildren(skel("skel-line"), skel("skel-bar"), skel("skel-line")); return; }
    if (status === "error") { body.replaceChildren(homeError(["storage"])); return; }
    const data = HOME.data.storage;
    if (!data.generated_at) {
      body.replaceChildren(h("div", {class: "home-empty", text:
        "No storage stats yet. They are written after the first nightly build."}));
      return;
    }
    const s = data.system || {};
    const segs = M.storageSegments(s);
    const f = s.forecast || {};
    const bar = h("div", {class: "stack-bar", role: "img", "aria-label": "Storage by kind: "
      + segs.map(g => `${g.label} ${fmtGB(g.gb)}`).join(", ")},
      segs.filter(g => g.pct > 0).map(g => {
        const part = h("span", {class: `stack-seg seg-${g.key}`, title: `${g.label}: ${fmtGB(g.gb)}`});
        part.style.width = g.pct + "%";
        return part;
      }));
    const legend = h("ul", {class: "stack-legend"}, segs.map(g =>
      h("li", null, h("span", {class: `stack-swatch seg-${g.key}`, "aria-hidden": "true"}),
        h("span", {class: "legend-label", text: g.label}), h("span", {class: "legend-gb", text: fmtGB(g.gb)}))));
    const runway = f.verdict === "runway" && f.runway_label ? `Disk lasts ${f.runway_label}`
      : f.verdict === "shortage" ? `Short by ${fmtGB(f.shortage_gb)}` + (f.runway_label ? ` \u00b7 ${f.runway_label}` : "")
      : f.runway_label ? f.runway_label.replace(/^./, c => c.toUpperCase()) : null;
    body.replaceChildren(...M.compactChildren([bar, legend,
      runway ? h("div", {class: "home-fact"}, h("span", {class: "fact-label", text: "Runway"}), h("span", {text: runway})) : null,
      h("div", {class: "home-retention", text: retentionText(s.retention || {})})]));
  },
};

function makeCamCard(name) {
  const img = h("img", {class: "cam-img", alt: `Latest frame from ${name}`, loading: "lazy", decoding: "async"});
  const none = h("div", {class: "cam-none", text: "No preview yet"});
  const shot = h("div", {class: "cam-shot"}, img, none);
  const badge = h("span", {class: "badge", "data-tone": "neutral"});
  const last = h("div", {class: "cam-last"});
  const strip = h("div", {class: "day-strip"});
  const links = h("div", {class: "cam-links"});
  const card = {
    el: h("article", {class: "cam-card", "aria-label": name},
      shot, h("div", {class: "cam-head"}, h("span", {class: "cam-name mono", text: name}), badge),
      last, strip, links),
    name, img, none, badge, last, strip, links, frame: null,
  };
  img.addEventListener("load", () => { shot.dataset.state = "ready"; });
  img.addEventListener("error", () => { shot.dataset.state = "none"; });
  shot.dataset.state = "none";
  return card;
}

function updateCamCard(card, c) {
  const state_ = M.cameraState(c.latest, c.today, homeAttention(),
    {full: M.diskFull((HOME.data.storage || {}).system, homeAttention())});
  card.badge.textContent = M.CAMERA_STATE_LABELS[state_];
  card.badge.dataset.tone = M.CAMERA_STATE_TONES[state_];

  const frame = c.latest && c.latest.frame;
  if (frame && frame !== card.frame) {
    card.frame = frame;
    // &f= changes only when the frame does, so the browser re-reads the picture
    // exactly then; the server makes the 480 px copy once per frame.
    card.img.src = `/api/cameras/${encodeURIComponent(c.name)}/latest.jpg?w=480&f=${encodeURIComponent(frame)}`;
  }
  const clock = frame && /^\d{6}\.jpg$/.test(frame.split("/")[1] || "")
    ? frame.split("/")[1].replace(/^(\d\d)(\d\d)(\d\d)\.jpg$/, "$1:$2:$3") : null;
  card.last.textContent = clock
    ? `Last frame ${clock} · ${M.ageLabel(c.latest.age_seconds)}` : "No frames yet";
  const paused = M.pauseLabel(((HOME.data.control || {}).paused || {})[c.name]);
  if (paused) card.last.textContent += ` · ${paused}`;

  // The 14-day strip: oldest to newest, today's cell from the live answer.
  const hist = HOME.data.history;
  card.strip.replaceChildren();
  if (!hist) {
    if (HOME.errors.history) {
      const retry = h("button", {type: "button", class: "button is-small is-text", text: "Retry"});
      retry.onclick = () => homeRetry(["history"]);
      card.strip.replaceChildren(h("span", {class: "strip-note", text: "Couldn't load the 14 days. "}), retry);
      card.strip.removeAttribute("role");
      card.strip.removeAttribute("aria-label");
    } else {
      card.strip.removeAttribute("role");
      card.strip.removeAttribute("aria-label");
      card.strip.replaceChildren(skel("skel-strip"));
    }
  } else {
    const days = (hist.days || []).slice().reverse();
    const cells = days.map((day, i) => {
      let row = (day.cameras || []).find(x => x.camera === c.name) || {};
      if (i === days.length - 1 && c.today && c.today.camera) row = c.today;
      return {date: day.date, pct: row.availability_pct};
    });
    cells.forEach(cell => {
      const level = M.dayLevel(cell.pct);
      const bar = h("span", {class: `day-cell is-${level}`,
        title: `${cell.date}: ${cell.pct == null ? "no data" : cell.pct + "%"}`});
      bar.style.height = (cell.pct == null ? 8 : Math.max(8, Math.round(cell.pct))) + "%";
      card.strip.append(bar);
    });
    card.strip.setAttribute("role", "img");
    card.strip.setAttribute("aria-label", `Capture availability, last ${cells.length} days: `
      + cells.map(x => x.pct == null ? "no data" : x.pct + "%").join(", "));
  }

  // Links. The day before comes from the history's own dates (the server's
  // calendar), not the browser's.
  const yesterday = hist && hist.days && hist.days[1] ? hist.days[1].date : null;
  const events = state.videosLoaded ? state.videos.filter(v => v.camera === c.name && v.type === "events").length : null;
  const link = (label, fn) => {
    const a = h("a", {href: "#", class: "cam-link", text: label});
    a.onclick = e => { e.preventDefault(); fn(); };
    return a;
  };
  card.links.replaceChildren(
    link("Yesterday", () => homeOpenVideo("daily", c.name, yesterday)),
    link("Yearly", () => homeOpenVideo("yearly", c.name)),
    link(events == null ? "Events" : `Events · ${events}`, () => homeOpenVideo("events", c.name)));
}

function renderHome() {
  if (homeMounted()) { homePoll(); return; }       // the Home link while already there
  document.getElementById("sidebar").innerHTML = "";
  const area = document.getElementById("player-area");

  HOME.gen += 1;
  HOME.data = {}; HOME.errors = {}; HOME.panels = {}; HOME.cards = {}; HOME.tiles = {};
  if (state.videosLoaded) HOME.data.videos = {videos: state.videos};

  const banner = h("div", {class: "home-attention", id: "home-banner", hidden: true, role: "status"});
  const tiles = h("div", {class: "home-tiles", id: "home-tiles"});
  const cams = h("div", {id: "home-cams"});
  const builds = homePanel("home-builds", "Latest builds", "daily", "All videos");
  const nights = homePanel("home-nights", "Build nights", "storage", "Storage");
  const record = homePanel("home-record", "On-demand event");
  const coming = homePanel("home-coming", "Coming up", "forecast", "Forecast");
  const storage = homePanel("home-storage", "Storage", "storage", "Storage");
  HOME.rec = null;
  HOME.panels = {banner, tiles, cams, record: record.body, builds: builds.body, nights: nights.body, coming: coming.body, storage: storage.body};
  HOME.root = h("div", {id: "home-view"},
    h("div", {class: "page-head"}, h("div", null,
      h("h2", {class: "page-title", text: "Home"}),
      h("div", {class: "page-sub", text: "How the cameras and builds are doing right now."}))),
    banner, tiles, cams,
    h("div", {class: "home-columns"}, h("div", {class: "home-side"}, record.el, builds.el, nights.el), h("div", {class: "home-side"}, coming.el, storage.el)));
  area.replaceChildren(HOME.root);

  // Paint every panel once (placeholders), then ask for the data. The cheap
  // current-state calls go first; the 14-day history is the slow one.
  Object.keys(HOME_RENDER).forEach(p => HOME_RENDER[p]());
  ["today", "status", "builds", "control", "storage", "forecast", "history"].forEach(homeFetch);
  HOME.lastPoll = Date.now();
  if (!HOME.timer) HOME.timer = setInterval(homeTick, M.HOME_POLL_MS);
}

// Poll for video-build activity and show a header indicator while a build runs.
let _lastBuildState = null;
let _lastBuild = null;   // the `last` record from /api/build-status (kind, label, finished_at, seconds, ok)

// The failed-build indicator is clickable: it says what failed and when, where
// to look, and (for the two kinds a rebuild button exists for) offers to retry.
async function showBuildFailure(entry, opts) {
  const last = entry || _lastBuild;
  if (!last || last.ok !== false) return;
  // Home passes readOnly: it shows what failed and why, and offers no rebuild.
  const readOnly = !!(opts && opts.readOnly);
  const kind = last.kind || "build";
  // The hover-preview redo (G13) is not a video build: no date, its own title.
  const previews = kind === "thumbs";
  const facts = h("ul", {class: "dialog-facts"}, ...[
    previews ? `Job: remake hover previews (${last.label || "all cameras"})` : `Kind: ${kind}`,
    last.camera ? `Camera: ${last.camera}` : null,
    last.label && !previews ? `${kind === "yearly" ? "Year" : "Date"}: ${last.label}` : null,
    last.reason ? `Reason: ${last.reason}` : null,
    last.finished_at ? `Finished: ${last.finished_at}` : null,
    last.seconds != null ? `Ran for: ${fmtDuration(last.seconds)}` : null,
  ].filter(Boolean).map(t => h("li", {text: t})));
  // Nightly builds run under reolapse-daily, night-mode builds are started by
  // capture, and Rebuild / Redo previews by the web app: name all three.
  const logs = "Check the service logs for the reason: "
    + "`journalctl -u reolapse-daily -u reolapse-build -u reolapse-web -u reolapse-capture`";
  const rebuildable = !readOnly && (kind === "daily" || kind === "yearly") && last.label;
  const trigger = (opts && opts.trigger) || document.getElementById("build-indicator");
  const again = await confirmDialog({
    // A gallery card can open a failure from weeks ago: name its day, don't call it "the last".
    title: previews ? "Remaking the hover previews failed"
      : opts && opts.dated && last.label ? `The ${kind} build for ${last.label} failed`
      : `The last ${kind} build failed`,
    body: [facts, logs],
    confirmLabel: rebuildable ? `Rebuild ${last.label}` : "Close",
    cancelLabel: rebuildable ? "Close" : null,
    trigger,
  });
  if (again && rebuildable) await startBuild(last.label, last.camera || "", null, kind);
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
    // Builds the web app or capture queued that the build runner has not started yet.
    const queued = Array.isArray(s.queued) ? s.queued : [];
    const waiting = !running && queued.length > 0;
    const failed = !running && !waiting && last.ok === false;
    el.classList.toggle("build-failed", failed);
    // Keyboard users get the same details the click opens.
    if (failed) { el.setAttribute("role", "button"); el.tabIndex = 0; }
    else { el.removeAttribute("role"); el.removeAttribute("tabindex"); }
    if (running) {
      // Built from text nodes rather than innerHTML: the detail carries camera
      // names straight out of config.yaml.
      const kind = s.kind ? s.kind + " " : "";
      el.textContent = "";
      el.appendChild(h("span", {class: "build-dot", "aria-hidden": "true"}));
      el.append(s.kind === "thumbs" ? "Remaking hover previews" : `Building ${kind}videos`);
      if (s.detail) el.append(` — ${s.detail}`);
      el.append("…");
      el.title = el.textContent.trim();   // full text when the header truncates
      el.hidden = false;
    } else if (waiting) {
      // Queued, not started. Say since when once it has waited a little, so a
      // build runner that is not running shows up instead of failing silently.
      const first = queued[0];
      const since = Date.parse(first.requested_at || "");
      const late = Number.isFinite(since) && Date.now() - since > 60000;
      el.textContent = "";
      el.appendChild(h("span", {class: "build-dot", "aria-hidden": "true"}));
      el.append(first.kind === "thumbs" ? "Queued: remaking hover previews"
                                         : `Queued: ${first.kind} build${first.label ? " for " + first.label : ""}`);
      if (queued.length > 1) el.append(` (+${queued.length - 1} more)`);
      if (late) el.append(` since ${new Date(since).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})}`);
      el.title = late ? "Waiting for the build runner (reolapse-build.service, or the scheduler in Docker)"
                      : "Waiting for the build runner to start it";
      el.hidden = false;
    } else if (last.ok === false) {
      // A failed build used to render nothing at all -- the indicator simply
      // hid itself -- so builds could stay broken for days with no sign of it
      // anywhere in the UI.
      const label = last.label ? ` (${last.label})` : "";
      el.textContent = "";
      el.appendChild(h("span", {class: "build-dot", "aria-hidden": "true"}));
      el.append(`Last ${last.kind || "build"} build failed${label}`);
      el.title = "Click for details and to rebuild";
      el.hidden = false;
    } else {
      el.hidden = true;
    }
    // A build that was running has just failed: say so without waiting for a look at the header.
    if (_lastBuildState === "running" && failed) {
      toast("error", `The ${last.kind || ""} build${last.label ? " for " + last.label : ""} failed. `
        + "Click the header indicator for details.", {title: "Build failed"});
    }
    // A build just finished — refresh the video list so the new one shows up
    // (skip while the user is on the Config page to avoid interrupting edits).
    if (_lastBuildState === "running" && !running && state.type !== "config") {
      load();
      if (state.type === "home" && homeMounted()) homePoll();   // the new video, build and status
    }
    _lastBuildState = s.state;
  } catch (e) { /* transient; try again next tick */ }
}
setInterval(pollBuildStatus, 8000);

// A link or reload on #config/<section> opens straight onto that section.
(function routeFromHash() {
  const legacy = M.legacyVideosHash(location.hash);
  if (legacy) history.replaceState(null, "", legacy);
  const videos = M.parseVideosHash(location.hash);
  if (videos) {
    state.type = "videos";
    G.filters = videos.filters;
    G.want = videos.v ? {key: videos.v, play: false} : null;   // a followed link opens paused
    return;
  }
  const section = M.sectionFromHash(location.hash);
  if (section) { state.type = "config"; state.configSection = section; }
}());

buildNav();
syncNav();
// Home draws its panels (each with its own placeholder) straight away instead of
// waiting for the video list, and so does Videos (it pages from the server; the
// full list only feeds a linked video and the player's nearby strip). Config
// and the rest still start from load().
if (state.type === "home") {
  refresh();
  load().catch(homeVideosFailed);
} else if (state.type === "videos") {
  refresh();
  load();
} else {
  load();
}
pollBuildStatus();
