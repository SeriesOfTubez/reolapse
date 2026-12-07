// RL-25: the Videos gallery's pure logic (model.js): the URL hash and the old-hash
// redirects, the query, month sections, the card tag line, paging labels, the
// player's clock readout and event spans, nearby days and stepping.
// Run with: node --test webapp/static/js/tests/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const M = require("../model.js");

const APP_JS = fs.readFileSync(path.join(__dirname, "..", "app.js"), "utf8");
const INDEX = fs.readFileSync(path.join(__dirname, "..", "..", "index.html"), "utf8");
const APP_CSS = fs.readFileSync(path.join(__dirname, "..", "..", "css", "app.css"), "utf8");

test.describe("hash", () => {
  test("the plain gallery is #videos and parses to the defaults", () => {
    assert.equal(M.videosHash(M.DEFAULT_VIDEO_FILTERS, null), "#videos");
    assert.deepEqual(M.parseVideosHash("#videos"), {filters: M.DEFAULT_VIDEO_FILTERS, v: null});
    assert.deepEqual(M.parseVideosHash("#videos?"), {filters: M.DEFAULT_VIDEO_FILTERS, v: null});
  });

  test("filters and the open video round-trip", () => {
    const filters = {type: "daily", camera: "front-yard", tag: "", when: "2026-11", page: 2, per: 24};
    const v = {camera: "front-yard", type: "daily", label: "2026-11-08"};
    const hash = M.videosHash(filters, v);
    assert.equal(hash, "#videos?type=daily&camera=front-yard&when=2026-11&page=2&per=24&v=front-yard/daily/2026-11-08");
    assert.deepEqual(M.parseVideosHash(hash), {filters, v});
    const ev = {camera: "back", type: "events", label: "2026-11-04_storm-2"};
    assert.deepEqual(M.parseVideosHash(M.videosHash({type: "events", tag: "storm"}, ev)).v, ev);
  });

  test("only what differs from the defaults is written", () => {
    assert.equal(M.videosHash({type: "yearly"}), "#videos?type=yearly");
    assert.equal(M.videosHash({page: 1, per: 48, when: "newest"}), "#videos");
  });

  test("anything invalid falls back to its default instead of being passed on", () => {
    const p = M.parseVideosHash("#videos?type=../x&camera=a/b&tag=Storm&when=2026-13&page=0&per=7&v=a/b");
    assert.deepEqual(p, {filters: M.DEFAULT_VIDEO_FILTERS, v: null});
    assert.equal(M.parseVideosHash("#videos?page=abc").filters.page, 1);
    assert.equal(M.parseVideosHash("#videos?page=2.5").filters.page, 1);
    assert.equal(M.parseVideosHash("#videos?when=2025").filters.when, "2025");
    assert.equal(M.parseVideosHash("#videos?v=a/weird/2026-01-01").v, null, "unknown type");
    assert.equal(M.parseVideosHash("#videos?v=a/daily/../../x").v, null);
    // Percent-encoded slashes decode before validation, so the result is held to the same rules.
    assert.deepEqual(M.parseVideosHash("#videos?v=a%2Fdaily%2F2026-01-01").v, {camera: "a", type: "daily", label: "2026-01-01"});
    assert.equal(M.parseVideosHash("#videos?v=a%2Fdaily%2F..%2F..").v, null);
  });

  test("other hashes are not the Videos view", () => {
    for (const h of ["", "#", "#config/capture", "#videosx", "#home", "#daily", undefined]) {
      assert.equal(M.parseVideosHash(h), null, String(h));
    }
  });

  test("old hashes redirect to the Videos view with the type filter", () => {
    assert.equal(M.legacyVideosHash("#daily"), "#videos?type=daily");
    assert.equal(M.legacyVideosHash("#yearly"), "#videos?type=yearly");
    assert.equal(M.legacyVideosHash("#events"), "#videos?type=events");
    for (const h of ["#videos", "#dailyx", "#config/capture", "", null]) assert.equal(M.legacyVideosHash(h), null, String(h));
    // ...and the redirect target is itself a valid Videos hash.
    assert.equal(M.parseVideosHash(M.legacyVideosHash("#events")).filters.type, "events");
  });

  test("app.js redirects at startup and on a hash change, and writes the hash as the filters change", () => {
    assert.equal([...APP_JS.matchAll(/M\.legacyVideosHash\(location\.hash\)/g)].length, 2);
    assert.match(APP_JS, /M\.videosHash\(G\.filters, G\.player && G\.player\.key\)/);
  });
});

test.describe("query and labels", () => {
  test("the API query always carries type, when, page and per, and only sends set filters", () => {
    assert.equal(M.videosQuery({}), "type=all&when=newest&page=1&per=48");
    assert.equal(M.videosQuery({type: "events", camera: "front", tag: "storm", when: "2026", page: 3, per: 96}),
      "type=events&camera=front&tag=storm&when=2026&page=3&per=96");
  });

  test("showing label, with an en dash, and the empty case", () => {
    assert.equal(M.showingLabel(207, 1, 48), "Showing 1–48 of 207");
    assert.equal(M.showingLabel(207, 5, 48), "Showing 193–207 of 207");
    assert.equal(M.showingLabel(48, 1, 48), "Showing 1–48 of 48");
    assert.equal(M.showingLabel(0, 1, 48), "No videos");
  });

  test("page buttons: first, last and the neighbours, gaps as null", () => {
    assert.deepEqual(M.pageList(1, 1), [1]);
    assert.deepEqual(M.pageList(1, 3), [1, 2, 3]);
    assert.deepEqual(M.pageList(5, 9), [1, null, 4, 5, 6, null, 9]);
    assert.deepEqual(M.pageList(1, 9), [1, 2, null, 9]);
    assert.deepEqual(M.pageList(9, 9), [1, null, 8, 9]);
    assert.deepEqual(M.pageList(2, 4), [1, 2, 3, 4]);
  });

  test("dates read as the cards and the player show them", () => {
    assert.equal(M.cardDate({type: "daily", label: "2026-11-08", date: "2026-11-08"}), "Sun, Nov 8");
    assert.equal(M.cardDate({type: "events", label: "2026-11-04_storm", date: "2026-11-04"}), "Wed, Nov 4");
    assert.equal(M.cardDate({type: "yearly", label: "2026"}), "2026");
    assert.equal(M.longDate({type: "daily", label: "2026-11-08"}), "Sunday, 8 November 2026");
    assert.equal(M.longDate({type: "yearly", label: "2025"}), "2025");
    assert.equal(M.monthLabel("2026-11"), "November 2026");
  });

  test("the When select lists Newest first, then each year and its months with counts", () => {
    const groups = M.whenOptions({years: [{year: "2026", count: 9}, {year: "2025", count: 1}],
                                  months: [{ym: "2026-11", count: 6}, {ym: "2026-10", count: 2}]}, "newest");
    assert.deepEqual(groups[0], {label: "", options: [{value: "newest", label: "Newest first"}]});
    assert.deepEqual(groups[1], {label: "2026", options: [
      {value: "2026", label: "All of 2026 · 9"}, {value: "2026-11", label: "November · 6"},
      {value: "2026-10", label: "October · 2"}]});
    assert.deepEqual(groups[2].options, [{value: "2025", label: "All of 2025 · 1"}]);
    // A choice the facets no longer list stays selectable.
    const kept = M.whenOptions({years: [], months: []}, "2024-03");
    assert.deepEqual(kept[kept.length - 1].options, [{value: "2024-03", label: "March 2024"}]);
  });
});

test.describe("cards", () => {
  test("the tag line comes from what events.jsonl recorded", () => {
    const ev = {type: "events", label: "2026-11-04_storm", tag: "storm",
                event: {tag: "storm", start: "17:35", end: "17:45", frames: 40}};
    assert.equal(M.cardTagLine(ev), "Storm · 17:35–17:45");
    assert.equal(M.cardTagLine({type: "events", label: "2026-12-06_full-moon", event: {tag: "full-moon", start: "20:00", end: "21:00"}}),
      "Full moon · 20:00–21:00");
    assert.equal(M.cardTagLine({type: "events", label: "2026-11-04_storm", tag: "storm"}), "Storm");
    assert.equal(M.cardTagLine({type: "events", label: "2026-11-04_wind-2"}), "Wind 2 · Nov 4");
    assert.equal(M.cardTagLine({type: "daily", label: "2026-11-04"}), null);
    assert.equal(M.cardTagLine({type: "yearly", label: "2026"}), null);
    // The dropped free-text tags ("gusts 53 km/h", "first snow") are not invented.
    assert.doesNotMatch(String(M.cardTagLine(ev)), /km\/h|windy|first|gap/i);
  });

  test("month sections: newest first, a failed card sits among the days around it", () => {
    const v = (camera, type, label) => ({camera, type, label, date: label.slice(0, 10)});
    const items = [v("front", "daily", "2026-11-05"), v("front", "daily", "2026-11-03"), v("front", "daily", "2026-10-31")];
    const failed = [{camera: "back", type: "daily", label: "2026-11-04", date: "2026-11-04", kind: "daily"}];
    const sections = M.monthSections(items, failed);
    assert.deepEqual(sections.map(s => [s.ym, s.label, s.cards.length]),
      [["2026-11", "November 2026", 3], ["2026-10", "October 2026", 1]]);
    assert.deepEqual(sections[0].cards.map(c => [c.kind, c.date]),
      [["video", "2026-11-05"], ["failed", "2026-11-04"], ["video", "2026-11-03"]]);
    assert.deepEqual(M.monthSections([], []), []);
  });

  test("a yearly card counts against the days so far in the current year, all of a past one", () => {
    const today = new Date(2026, 11, 7);
    assert.deepEqual(M.yearDays(2026, today), {total: 365, through: 341, partial: true});
    assert.deepEqual(M.yearDays(2025, today), {total: 365, through: 365, partial: false});
    assert.equal(M.yearDays(2024, today).total, 366);
    assert.equal(M.yearDays(2000, today).total, 366);
    assert.equal(M.yearDays(2100, new Date(2100, 0, 1)).total, 365);
  });

  test("hover scrub maps the pointer to one of 12 frames and a background-position", () => {
    assert.equal(M.SPRITE_FRAMES, 12);
    assert.equal(M.spriteFrame(0), 0);
    assert.equal(M.spriteFrame(0.5), 6);
    assert.equal(M.spriteFrame(1), 11, "the right edge is the last frame, not a 13th");
    assert.equal(M.spriteFrame(-3), 0);
    assert.equal(M.spriteFrame(7), 11);
    assert.equal(M.spriteFrame(NaN), 0);
    assert.equal(M.spritePosition(0), 0);
    assert.equal(M.spritePosition(11), 100);
    assert.equal(M.spritePosition(6), 54.55);
    assert.equal(M.spritePosition(0, 1), 0);
  });

  test("the card sets the sprite through the CSSOM, never touch, and gives the poster back on leave", () => {
    const fn = APP_JS.slice(APP_JS.indexOf("function makeVideoCard(item)"));
    const body = fn.slice(0, fn.indexOf("\n}\n"));
    assert.match(body, /sprite\.style\.backgroundImage = cssUrl\(item\.sprite\)/);
    assert.match(body, /sprite\.style\.backgroundPosition = /);
    assert.match(body, /e\.pointerType === "touch"\) return/);
    assert.match(body, /"pointerleave", \(\) => sprite\.classList\.remove\("is-on"\)/);
    assert.match(body, /M\.spriteFrame\(/);
  });
});

test.describe("player", () => {
  const times = [];
  for (let i = 0; i < 100; i++) times.push(8 * 3600 + i * 60);        // 08:00 .. 09:39, 100 frames

  test("frames file validation: version 1, a non-empty list of whole non-negative seconds", () => {
    assert.deepEqual(M.validFrames({v: 1, times: [1, 2, 3]}), [1, 2, 3]);
    for (const bad of [null, {}, {v: 2, times: [1]}, {v: 1, times: []}, {v: 1, times: [1.5]},
                       {v: 1, times: [-1]}, {v: 1, times: "x"}, {v: 1, times: [1, "2"]}, [1, 2]]) {
      assert.equal(M.validFrames(bad), null, JSON.stringify(bad));
    }
  });

  test("currentTime maps to a frame and a clock time", () => {
    assert.equal(M.frameIndexAt(100, 0, 10), 0);
    assert.equal(M.frameIndexAt(100, 5, 10), 50);
    assert.equal(M.frameIndexAt(100, 10, 10), 99, "the end is the last frame");
    assert.equal(M.frameIndexAt(100, 99, 10), 99);
    assert.equal(M.frameIndexAt(100, -1, 10), 0);
    assert.equal(M.frameIndexAt(0, 1, 10), null);
    assert.equal(M.frameIndexAt(100, 1, 0), null);
    assert.equal(M.frameIndexAt(100, 1, NaN), null);
    assert.equal(M.clockAt(times, 0, 10), "08:00");
    assert.equal(M.clockAt(times, 5, 10), "08:50");
    assert.equal(M.clockAt(times, 10, 10), "09:39");
    assert.equal(M.clockAt(null, 5, 10), null);
    assert.equal(M.clockText(0), "00:00");
    assert.equal(M.clockText(86340), "23:59");
    assert.equal(M.clockText(86400 + 7200), "02:00", "a time past midnight wraps");
  });

  test("an event span maps onto the timeline as a fraction of the video", () => {
    const [bar] = M.eventBars([{tag: "storm", start: "08:20", end: "08:29"}], times);
    assert.equal(bar.tag, "storm");
    assert.equal(bar.left, 0.2);                       // frame 20 of 100
    assert.equal(bar.width, 0.1);                      // 08:20 through 08:29 = 10 frames
  });

  test("a span's end minute is inclusive: frames inside that minute are on the bar", () => {
    // 10-second frames 13:20:00..13:39:50; events.jsonl spans are minute-granular.
    const fine = Array.from({length: 120}, (_, i) => 13 * 3600 + 20 * 60 + i * 10);
    const [bar] = M.eventBars([{tag: "storm", start: "13:25", end: "13:35"}], fine);
    assert.equal(bar.left, 30 / 120);                  // 13:25:00 is frame 30
    assert.equal(bar.width, (95 - 30 + 1) / 120);      // through 13:35:50 (frame 95), not 13:35:00
  });

  test("spans are clamped to the video's first and last frame; spans wholly outside are dropped", () => {
    const bars = M.eventBars([
      {tag: "wind", start: "07:00", end: "08:09"},     // starts before the video
      {tag: "storm", start: "09:30", end: "11:00"},    // runs past the end
      {tag: "snow", start: "05:00", end: "06:00"},     // wholly before
      {tag: "snow", start: "12:00", end: "13:00"},     // wholly after
      {tag: "bad", start: "nope", end: "09:00"},
      {tag: "backwards", start: "09:00", end: "08:00"}], times);
    assert.deepEqual(bars.map(b => b.tag), ["wind", "storm"]);
    assert.equal(bars[0].left, 0, "clamped to the first frame");
    assert.equal(bars[0].width, 0.1);                  // frames 0..9
    assert.equal(bars[1].left, 0.9);
    assert.ok(Math.abs(bars[1].left + bars[1].width - 1) < 1e-9, "clamped to the last frame");
    assert.deepEqual(M.eventBars([{tag: "storm", start: "08:00", end: "09:00"}], []), []);
    assert.deepEqual(M.eventBars(undefined, times), []);
  });

  test("meta line: length, frames (from the file when there is one), size, built", () => {
    const item = {duration_s: 42, size_mb: 412.5, built_at: "2026-12-06T00:12:00+00:00"};
    const now = Date.parse("2026-12-06T12:00:00+00:00");
    assert.match(M.playerMeta(item, 2880, now), /^42 s · 2,880 frames · 412\.5 MB · built /);
    assert.doesNotMatch(M.playerMeta(item, null, now), /frames/);
    assert.match(M.playerMeta({duration_s: null, size_mb: 3, event: {frames: 40}}, null, now), /^40 frames · 3 MB$/);
  });

  test("nearby days: seven of the same camera and type, sliding at either end", () => {
    const vids = [];
    for (let d = 1; d <= 20; d++) vids.push({camera: "front", type: "daily", label: `2026-11-${String(d).padStart(2, "0")}`});
    vids.push({camera: "back", type: "daily", label: "2026-11-10"}, {camera: "front", type: "events", label: "2026-11-10_storm"});
    const labels = cur => M.nearbyVideos(vids, cur, 7).map(v => v.label.slice(8));
    assert.deepEqual(labels(vids[9]), ["07", "08", "09", "10", "11", "12", "13"]);
    assert.deepEqual(labels(vids[0]), ["01", "02", "03", "04", "05", "06", "07"]);
    assert.deepEqual(labels(vids[19]), ["14", "15", "16", "17", "18", "19", "20"]);
    assert.deepEqual(M.nearbyVideos(vids, {camera: "front", type: "daily", label: "1999-01-01"}, 7), []);
    assert.equal(M.nearbyVideos(vids.slice(0, 3), vids[1], 7).length, 3, "fewer than seven: all of them");
  });

  test("stepping walks the list across pages and stops at its two ends", () => {
    const at = (page, index, count = 48, pages = 3) => ({page, index, count, pages});
    assert.deepEqual(M.stepPlan(at(1, 5), "older"), {page: 1, index: 6});
    assert.deepEqual(M.stepPlan(at(1, 5), "newer"), {page: 1, index: 4});
    assert.deepEqual(M.stepPlan(at(1, 47), "older"), {page: 2, index: 0});
    assert.deepEqual(M.stepPlan(at(2, 0), "newer"), {page: 1, index: "last"});
    assert.equal(M.stepPlan(at(1, 0), "newer"), null, "the newest video of all");
    assert.equal(M.stepPlan(at(3, 9, 10), "older"), null, "the oldest video of all");
    assert.deepEqual(M.stepPlan(at(3, 8, 10), "older"), {page: 3, index: 9});
  });
});

test.describe("page wiring", () => {
  test("the page has the player dialog, labelled, and no header camera picker", () => {
    assert.match(INDEX, /<dialog id="player-dialog" class="dialog player-dialog" aria-labelledby="player-title"><\/dialog>/);
    assert.ok(!INDEX.includes("camera-select"));
  });

  test("the player shows Download as the one primary button and Delete as a danger button behind a confirm", () => {
    const fn = APP_JS.slice(APP_JS.indexOf("function openPlayer(item, opts)"));
    const body = fn.slice(0, fn.indexOf("\n}\n"));
    assert.equal([...body.matchAll(/is-primary/g)].length, 1);
    assert.match(body, /is-danger is-outlined del/);
    assert.match(APP_JS, /async function deletePlayerVideo[\s\S]*?confirmDialog\(\{[\s\S]*?danger: true/);
    assert.match(body, /M\.nearbyVideos\(state\.videos, item, 7\)/);
    assert.match(body, /M\.stepPlan\(pos, "older"\)/);
  });

  test("the gallery's failed-build card opens the build-failure dialog, which can Rebuild", () => {
    assert.match(APP_JS, /card\.onclick = \(\) => showBuildFailure\(\{/);
    assert.match(APP_JS, /startBuild\(last\.label, last\.camera \|\| "", null, kind\)/);
    // An old failure is named by its day, not called "the last" build.
    assert.match(APP_JS, /finished_at: c\.finished_at\}, \{trigger: card, dated: true\}\)/);
    assert.match(APP_JS, /opts\.dated && last\.label \? `The \$\{kind\} build for \$\{last\.label\} failed`/);
  });

  test("Videos draws from its paged query without waiting for the full list; a linked video waits for it", () => {
    assert.match(APP_JS, /\} else if \(state\.type === "videos"\) \{\n  refresh\(\);\n  load\(\);/);
    assert.match(APP_JS, /if \(G\.want && state\.videosLoaded\) \{/);
  });

  test("a failed hover-preview redo gets its own title and no date line", () => {
    const fn = APP_JS.slice(APP_JS.indexOf("async function showBuildFailure("), APP_JS.indexOf("(function wireBuildIndicator"));
    assert.match(fn, /const previews = kind === "thumbs";/);
    assert.match(fn, /title: previews \? "Remaking the hover previews failed"/);
    assert.match(fn, /last\.label && !previews \?/);
  });

  test("opening the player from a card adds one history entry that Back (or closing) takes away", () => {
    const open = APP_JS.slice(APP_JS.indexOf("function openPlayer("), APP_JS.indexOf("async function loadPlayerFrames("));
    assert.match(open, /const push = !dlg\.open && !opts\.replace;/);
    assert.match(open, /syncHash\(push \? \{\} : \{replace: true\}\)/);
    const close = APP_JS.slice(APP_JS.indexOf("function closePlayer("), APP_JS.indexOf("async function deletePlayerVideo("));
    assert.match(close, /if \(pushed && pushed === M\.videosHash\(G\.filters\)\) history\.back\(\);/);
  });

  test("a stuck month heading sits flush with the scroller's edge, not a gutter below it", () => {
    const rule = APP_CSS.slice(APP_CSS.indexOf(".vg-head {"), APP_CSS.indexOf("}", APP_CSS.indexOf(".vg-head {")));
    assert.match(rule, /position: sticky; top: calc\(-1 \* var\(--gutter\)\)/);
    assert.match(APP_CSS, /#player-area \{[^}]*padding: var\(--gutter\)/, "the offset matches the scroller's padding");
  });

  test("the progress bar and the sprite use no accent; the accent stays on primary buttons, focus and selection", () => {
    const css = APP_CSS.slice(APP_CSS.indexOf("videos gallery (RL-25)"), APP_CSS.indexOf("---- home"));
    assert.ok(css.length > 2000);
    const uses = css.split("\n").filter(l => /var\(--accent/.test(l));
    for (const l of uses) assert.match(l, /is-selected|is-current|accent-quiet/, "accent used outside selection: " + l.trim());
    assert.match(css, /\.vc-progress-fill \{[^}]*background: var\(--text-2\)/);
  });

  test("dynamic styles go through the CSSOM: no style attribute is built in the gallery code", () => {
    const code = APP_JS.slice(APP_JS.indexOf("const G = {"), APP_JS.indexOf("// What deleting each video type"));
    assert.ok(!/setAttribute\("style"|cssText|"style":|style: /.test(code));
    assert.ok(!/innerHTML/.test(code));
    assert.match(code, /\.style\.width = /);
    assert.match(code, /\.style\.left = /);
  });

  test("Home links point at the Videos view with filters", () => {
    assert.match(APP_JS, /link\(events == null \? "Events" : `Events · \$\{events\}`, \(\) => homeOpenVideo\("events", c\.name\)\)/);
    const fn = APP_JS.slice(APP_JS.indexOf("function homeOpenVideo(type, camera, label)"));
    const body = fn.slice(0, fn.indexOf("\n}\n"));
    assert.match(body, /state\.type = "videos"/);
    assert.match(body, /\{type, camera: camera && state\.cameras\.includes\(camera\) \? camera : ""\}/);
    assert.match(body, /play: true/);
  });
});

// G13: the hover-preview detail setting and the redo buttons (source-level, like the
// rest of the Config page checks: app.js is not loaded into a DOM here).
test.describe("sprite detail setting and redo", () => {
  const section = APP_JS.slice(APP_JS.indexOf("function buildStorageSection()"),
                               APP_JS.indexOf("function buildWebSection()"));
  const redoCode = section.slice(section.indexOf("function spriteRedoRow()"));
  const redoFn = redoCode.slice(0, redoCode.indexOf("\nasync function changeSpriteRedo"));

  test("the Storage section has the detail select with its two labelled options", () => {
    assert.match(section, /sec\.appendChild\(spriteDetailRow\(\)\)/);
    assert.match(section, /sec\.appendChild\(spriteRedoRow\(\)\)/);
    assert.match(section, /labelledSelectField\("storage\.sprite_detail"/);
    assert.match(section, /\["fast", "Fast \(keyframes\)"\], \["exact", "Exact \(every frame\)"\]/);
    assert.match(section, /"Hover-preview detail"/);
    assert.match(section, /default: "fast"/);
  });

  test("the cost hint is always visible: its own paragraph, not the fold fieldRow makes", () => {
    const row = section.slice(section.indexOf("function spriteDetailRow()"), section.indexOf("// G13b"));
    assert.match(row, /fieldRow\("Hover-preview detail", ""/, "no folded hint text");
    assert.match(row, /h\("p", \{class: "help cfg-sprite-hint", text: SPRITE_DETAIL_HINT\}\)/);
    const hint = /const SPRITE_DETAIL_HINT = ([\s\S]*?);\n/.exec(section)[1];
    for (const part of ["about 2 min per long daily video on a 2-core host", "about 4 s with Fast",
                        "Applies to videos built from now on", "use Redo to remake existing previews"]) {
      assert.ok(hint.replace(/"\s*\+\s*"/g, "").includes(part), part);
    }
  });

  test("two non-primary buttons plus Cancel when queued, and the queued line", () => {
    assert.match(redoFn, /text: "Redo previews now"/);
    assert.match(redoFn, /text: "Redo tonight"/);
    assert.match(redoFn, /text: "Cancel"/);
    assert.match(redoFn, /"Preview redo queued for tonight"/);
    assert.ok(!/is-primary|is-link|is-info|is-success/.test(redoFn), "Save stays the page's one primary");
    assert.match(redoFn, /const queued = !!\(state\.spriteRedo && state\.spriteRedo\.queued\)/);
    assert.match(redoFn, /const cancel = queued \?/);
  });

  test("both buttons ask first, with the cost and the video count in the body", () => {
    const now = redoFn.slice(redoFn.indexOf("now.onclick"), redoFn.indexOf("tonight.onclick"));
    assert.match(now, /await confirmDialog\(/);
    assert.ok(now.indexOf("confirmDialog") < now.indexOf('startBuild("", null, now, "thumbs")'),
              "the build starts only after the confirm");
    const tonight = redoFn.slice(redoFn.indexOf("tonight.onclick"), redoFn.indexOf("if (cancel)"));
    assert.match(tonight, /await confirmDialog\(/);
    assert.ok(tonight.indexOf("confirmDialog") < tonight.indexOf('changeSpriteRedo("POST"'));
    const body = section.slice(section.indexOf("function spriteRedoBody"), section.indexOf("function spriteRedoRow"));
    assert.match(body, /Remakes the hover preview of \$\{what\} with the current detail setting/);
    assert.match(body, /about 30 min for 311 videos with Fast; Exact can take hours/);
    assert.match(body, /all \$\{count\} videos/);
    assert.match(redoFn, /state\.videosLoaded \? state\.videos\.length : 0/);
  });

  test("Now goes through the authenticated build route, Tonight and Cancel through /api/sprite-redo", () => {
    assert.match(APP_JS, /\{kind: "thumbs", redo: true, camera: camera \|\| null\}/);
    assert.match(APP_JS, /fetch\("\/api\/sprite-redo", \{method,/);
    assert.match(redoFn, /changeSpriteRedo\("DELETE", cancel\)/);
    assert.match(APP_JS, /state\.spriteRedo = data\.sprite_redo \|\| \{queued: false\}/);
    assert.match(APP_JS, /res\.status === 401/);
  });

  test("the setting is a 'Next build' setting that names the line that reads it", () => {
    const e = M.APPLIES["storage.sprite_detail"];
    assert.equal(e.when, "build");
    const m = /^build_timelapse\.py:(\d+)$/.exec(e.consumer);
    assert.ok(m, e.consumer);
    const lines = fs.readFileSync(path.join(__dirname, "..", "..", "..", "..", "build_timelapse.py"), "utf8").split("\n");
    assert.match(lines[Number(m[1]) - 1], /sprite_detail=sprite_detail_setting\(cfg/);
    assert.equal(M.appliesTag("storage.sprite_detail").text, "Next build");
  });

  test("the header indicator says what a redo is, not 'Building thumbs videos'", () => {
    assert.match(APP_JS, /s\.kind === "thumbs" \? "Remaking hover previews"/);
  });
});
