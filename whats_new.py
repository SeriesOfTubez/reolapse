"""RL-59: the "What's new" banner's data.

Two small jobs, both best-effort (a failure logs and shows no banner, never
blocks the web service):

* record_version(root): keep <storage root>/version_state.json, which says
  whether this process is the first one to run after an upgrade.
* parse_changelog / whats_new_payload: turn the running version's CHANGELOG.md
  section into plain-text sections for GET /api/whats-new.

No markdown library: the changelog uses one fixed shape (see CHANGELOG.md).
"""

import json
import logging
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

log = logging.getLogger("timelapse")

STATE_NAME = "version_state.json"
# Files a storage root only has when ReoLapse has already run there. A root with
# none of them is a fresh install; with one of them and no version_state.json it
# predates this feature, so the first start is treated as an upgrade.
PREDATES_MARKERS = ("storage_stats.json", "build_history.jsonl", "events.jsonl")
RELEASES_URL = "https://github.com/SeriesOfTubez/reolapse/releases/tag/v"
UPGRADE_NOTES = "Upgrade notes"

_H2 = re.compile(r"^## \[([^\]]+)\]")
_H3 = re.compile(r"^### (.+?)\s*$")
_TOP = re.compile(r"^[-*] (.*)$")
_NESTED = re.compile(r"^\s+[-*] (.*)$")


def _now():
    return datetime.now().astimezone()


def _write_state(path, state):
    """Atomic: temp file in the same directory, then os.replace."""
    fd, tmp = tempfile.mkstemp(prefix=".version_state.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def record_version(root, version, now=None):
    """Record the version this process runs and return the state dict, or None
    when it could not be read or written. Idempotent: workers that start after
    the first one find current == version and change nothing. Two workers racing
    on the very first start both write the same previous/current (only
    upgraded_at can differ by milliseconds), so the outcome is the same."""
    try:
        root = Path(root)
        path = root / STATE_NAME
        state = None
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("current"), str):
                state = loaded
        except (OSError, ValueError):
            state = None
        stamp = (now or _now()).isoformat(timespec="seconds")
        if state is None:
            predates = any((root / name).exists() for name in PREDATES_MARKERS)
            state = {"current": version, "previous": None,
                     "upgraded_at": stamp if predates else None}
        elif state["current"] != version:
            state = {"current": version, "previous": state["current"], "upgraded_at": stamp}
        else:
            return state
        _write_state(path, state)
        return state
    except Exception as exc:  # never block startup
        log.warning("could not record the running version (%s): %s", type(exc).__name__, exc)
        return None


def read_state(root):
    try:
        data = json.loads((Path(root) / STATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def version_is_tagged(app_root, version):
    """True when git has a tag v<version> (read from .git, no subprocess). No
    .git (a Docker image) reads as untagged."""
    git = Path(app_root) / ".git"
    tag = f"v{version}"
    try:
        if (git / "refs" / "tags" / tag).is_file():
            return True
        packed = (git / "packed-refs").read_text(encoding="utf-8")
    except OSError:
        return False
    return any(line.rstrip().endswith(f"refs/tags/{tag}") for line in packed.splitlines())


def _section_lines(text, heading):
    """The lines under `## [heading]`, up to the next `## `."""
    out, inside = [], False
    for line in text.splitlines():
        m = _H2.match(line)
        if m:
            if inside:
                break
            inside = m.group(1).strip().lower() == heading.lower()
            continue
        if inside:
            out.append(line)
    return out if inside or out else None


def _has_section(text, heading):
    return any((m := _H2.match(l)) and m.group(1).strip().lower() == heading.lower()
               for l in text.splitlines())


def _parse_section(lines):
    """[{"title", "items"}]: top-level bullets as items. A nested bullet is
    appended to its parent after " — ", and an indented continuation line after
    a space, so every item stays one plain string."""
    sections, cur, item = [], None, None
    for line in lines:
        h = _H3.match(line)
        if h:
            cur, item = {"title": h.group(1), "items": []}, None
            sections.append(cur)
            continue
        if cur is None:
            continue
        top, nested = _TOP.match(line), _NESTED.match(line)
        if top:
            cur["items"].append(top.group(1).strip())
            item = len(cur["items"]) - 1
        elif nested and item is not None:
            cur["items"][item] += " — " + nested.group(1).strip()
        elif line.startswith(" ") and line.strip() and item is not None:
            cur["items"][item] += " " + line.strip()
        elif not line.strip():
            continue
        else:
            item = None
    return [s for s in sections if s["items"]]


def parse_changelog(text, version, tagged=True):
    """Sections for `version`. Upgrade notes win when present. Falls back to
    [Unreleased] only when the version has no section and is not tagged (a
    release branch). None when nothing usable."""
    if not isinstance(text, str):
        return None
    heading = version
    if not _has_section(text, version):
        if tagged or not _has_section(text, "Unreleased"):
            return None
        heading = "Unreleased"
    sections = _parse_section(_section_lines(text, heading) or [])
    notes = [s for s in sections if s["title"].lower() == UPGRADE_NOTES.lower()]
    sections = notes[:1] if notes else sections
    return sections or None


_cache = {}


def load_sections(app_root, version):
    """Parsed once per process (the changelog cannot change under a running
    version)."""
    key = (str(app_root), version)
    if key not in _cache:
        try:
            text = (Path(app_root) / "CHANGELOG.md").read_text(encoding="utf-8")
            _cache[key] = parse_changelog(text, version, version_is_tagged(app_root, version))
        except (OSError, ValueError):
            _cache[key] = None
    return _cache[key]


def whats_new_payload(state, version, days, app_root, now=None):
    """The /api/whats-new body. Only fixed keys; never a path or an exception."""
    hidden = {"show": False, "version": version, "previous": None, "upgraded_at": None,
              "sections": [], "changelog_url": RELEASES_URL + version}
    if not isinstance(state, dict) or days <= 0 or state.get("current") != version:
        return hidden
    stamp = state.get("upgraded_at")
    try:
        when = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return hidden
    now = now or _now()
    if when.tzinfo is None:
        when = when.astimezone()
    age = (now - when).total_seconds()
    sections = load_sections(app_root, version)
    if age < 0 or age > days * 86400 or not sections:
        return hidden
    previous = state.get("previous")
    return {"show": True, "version": version,
            "previous": previous if isinstance(previous, str) else None,
            "upgraded_at": stamp, "sections": sections,
            "changelog_url": RELEASES_URL + version}
