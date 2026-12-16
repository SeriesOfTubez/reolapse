"""RL-59: the "What's new" banner's server side (version_state.json, the
CHANGELOG parser, GET /api/whats-new) and the Docker copy of CHANGELOG.md."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import common  # noqa: E402
import whats_new  # noqa: E402
from webapp import app as webapp  # noqa: E402

NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)

FIXTURE = """# Changelog

## [Unreleased]

### Upgrade notes
- Unreleased note one.
- Unreleased note two with `code` and **bold**.

### Added
- Unreleased added thing.

## [0.8.0] - 2026-12-20

### Added
- **Big thing.** First line
  continues here.
  - nested detail
- Small thing.

### Fixed
- A fix.

## [0.7.0] - 2026-12-07

### Upgrade notes
- Old note.

### Added
- Old thing.
"""

TITLES = lambda secs: [s["title"] for s in secs]  # noqa: E731


class Tmp(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        whats_new._cache.clear()

    def state(self):
        return json.loads((self.root / whats_new.STATE_NAME).read_text(encoding="utf-8"))


class VersionState(Tmp):
    def test_fresh_install_writes_a_baseline_and_no_banner(self):
        self.assertEqual(list(self.root.iterdir()), [], "precondition: empty root")
        got = whats_new.record_version(self.root, "0.8.0", now=NOW)
        self.assertEqual(got, {"current": "0.8.0", "previous": None, "upgraded_at": None})
        self.assertEqual(self.state(), got)

    def test_existing_data_without_a_state_file_counts_as_an_upgrade_without_previous(self):
        for marker in whats_new.PREDATES_MARKERS:
            with self.subTest(marker=marker):
                root = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, root, ignore_errors=True)
                (root / marker).write_text("x")
                self.assertFalse((root / whats_new.STATE_NAME).exists(), "precondition")
                got = whats_new.record_version(root, "0.8.0", now=NOW)
                self.assertIsNone(got["previous"])
                self.assertEqual(got["upgraded_at"], NOW.isoformat(timespec="seconds"))

    def test_same_version_is_left_alone(self):
        first = whats_new.record_version(self.root, "0.8.0", now=NOW)
        path = self.root / whats_new.STATE_NAME
        before = path.stat().st_mtime_ns
        later = whats_new.record_version(self.root, "0.8.0", now=NOW + timedelta(days=3))
        self.assertEqual(later, first)
        self.assertEqual(path.stat().st_mtime_ns, before, "not rewritten")

    def test_a_new_version_sets_previous_and_upgraded_at(self):
        whats_new.record_version(self.root, "0.8.0", now=NOW)
        got = whats_new.record_version(self.root, "0.9.0", now=NOW + timedelta(days=1))
        self.assertEqual(got["previous"], "0.8.0")
        self.assertEqual(got["current"], "0.9.0")
        self.assertEqual(got["upgraded_at"], (NOW + timedelta(days=1)).isoformat(timespec="seconds"))
        self.assertEqual(self.state(), got)
        # A second worker starting on the same version changes nothing.
        self.assertEqual(whats_new.record_version(self.root, "0.9.0", now=NOW + timedelta(days=2)), got)

    def test_corrupt_state_file_is_treated_like_a_missing_one(self):
        (self.root / whats_new.STATE_NAME).write_text("{not json")
        got = whats_new.record_version(self.root, "0.8.0", now=NOW)
        self.assertEqual(got["current"], "0.8.0")
        self.assertEqual(self.state()["current"], "0.8.0")

    def test_unwritable_root_does_not_raise(self):
        missing = self.root / "does" / "not" / "exist"
        self.assertFalse(missing.exists(), "precondition: the directory is not there to write into")
        with self.assertLogs("timelapse", level="WARNING") as logs:
            self.assertIsNone(whats_new.record_version(missing, "0.8.0", now=NOW))
        self.assertTrue(any("could not record" in l for l in logs.output))
        with mock.patch.object(whats_new.os, "replace", side_effect=PermissionError("denied")):
            with self.assertLogs("timelapse", level="WARNING"):
                self.assertIsNone(whats_new.record_version(self.root, "0.8.0", now=NOW))
        self.assertEqual([p.name for p in self.root.iterdir()], [], "no temp file left behind")


class Parsing(unittest.TestCase):
    def test_upgrade_notes_win_for_the_running_version(self):
        secs = whats_new.parse_changelog(FIXTURE.replace("### Added\n- **Big", "### Upgrade notes\n- Move it.\n\n### Added\n- **Big", 1),
                                         "0.8.0", tagged=True)
        self.assertEqual(TITLES(secs), ["Upgrade notes"])
        self.assertEqual(secs[0]["items"], ["Move it."])

    def test_all_subsections_when_there_are_no_upgrade_notes(self):
        secs = whats_new.parse_changelog(FIXTURE, "0.8.0", tagged=True)
        self.assertEqual(TITLES(secs), ["Added", "Fixed"])
        self.assertEqual(secs[0]["items"], [
            "**Big thing.** First line continues here. — nested detail", "Small thing."])
        self.assertEqual(secs[1]["items"], ["A fix."])

    def test_unreleased_is_used_only_when_the_version_has_no_section_and_is_untagged(self):
        text = FIXTURE.replace("## [0.8.0] - 2026-12-20", "## [0.7.5] - 2026-12-20")
        self.assertIsNone(whats_new._section_lines(text, "0.8.0"), "precondition: no 0.8.0 section")
        secs = whats_new.parse_changelog(text, "0.8.0", tagged=False)
        self.assertEqual(TITLES(secs), ["Upgrade notes"])
        self.assertIn("Unreleased note one.", secs[0]["items"])
        self.assertIsNone(whats_new.parse_changelog(text, "0.8.0", tagged=True), "tagged: no fallback")

    def test_a_present_section_is_never_replaced_by_unreleased(self):
        secs = whats_new.parse_changelog(FIXTURE, "0.8.0", tagged=False)
        self.assertEqual(TITLES(secs), ["Added", "Fixed"])

    def test_garbage_and_missing_give_none(self):
        for bad in (None, "", "no headings at all", "## [0.8.0]\nno subsections\n"):
            self.assertIsNone(whats_new.parse_changelog(bad, "0.8.0", tagged=False), repr(bad))

    def test_tag_detection_reads_git_without_running_it(self):
        git = self.tmp_git = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, git, ignore_errors=True)
        self.assertFalse(whats_new.version_is_tagged(git, "0.8.0"), "no .git at all")
        (git / ".git").mkdir()
        (git / ".git" / "packed-refs").write_text("abc refs/tags/v0.7.0\n")
        self.assertFalse(whats_new.version_is_tagged(git, "0.8.0"))
        self.assertTrue(whats_new.version_is_tagged(git, "0.7.0"))
        (git / ".git" / "refs" / "tags").mkdir(parents=True)
        (git / ".git" / "refs" / "tags" / "v0.8.0").write_text("abc\n")
        self.assertTrue(whats_new.version_is_tagged(git, "0.8.0"))

    def test_the_real_changelog_yields_the_upgrade_notes(self):
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("## [Unreleased]", text, "precondition: this is a release branch")
        secs = whats_new.parse_changelog(text, common.APP_VERSION, tagged=False)
        self.assertIsNotNone(secs, "the running version's changelog parses")
        self.assertEqual(TITLES(secs), ["Upgrade notes"])
        joined = " ".join(secs[0]["items"])
        for needle in ("config/config.yaml", "start_event", "Queued"):
            self.assertIn(needle, joined)
        self.assertTrue(all("\n" not in i for i in secs[0]["items"]))


def write_config(root, **web):
    cfg = {"cameras": [{"name": "front", "host": "192.0.2.10", "channel": 0,
                        "username": "admin", "password": "${REOLINK_PASSWORD}"}],
           "capture": {"interval_seconds": 60}, "storage": {"root": str(root)},
           "daily_video": {}, "yearly": {}, "webapp": dict({"accent_color": "indigo"}, **web)}
    path = Path(root).parent / (Path(root).name + "-config.yaml")
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return path


class Route(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.app_root = self.tmp / "app"
        self.app_root.mkdir()
        (self.app_root / "CHANGELOG.md").write_text(FIXTURE, encoding="utf-8")
        whats_new._cache.clear()
        env = mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(self.tmp / "state"),
                                           "REOLINK_PASSWORD": "x"})
        env.start()
        self.addCleanup(env.stop)
        (self.tmp / "state").mkdir()

    def client(self, version="0.8.0", **web):
        path = write_config(self.data, **web)
        patches = [mock.patch.object(webapp, "APP_VERSION", version),
                   mock.patch.object(webapp, "APP_ROOT", self.app_root)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        app = webapp.create_app(common.load_config(str(path)), path)
        return app.test_client()

    def seed(self, **state):
        (self.data / whats_new.STATE_NAME).write_text(json.dumps(state), encoding="utf-8")

    def stamp(self, days_ago):
        return (datetime.now().astimezone() - timedelta(days=days_ago)).isoformat(timespec="seconds")

    def test_shown_inside_the_window_and_hidden_after_it(self):
        self.seed(current="0.7.0", previous=None, upgraded_at=self.stamp(1))
        body = self.client().get("/api/whats-new").get_json()   # create_app records 0.8.0
        self.assertTrue(body["show"])
        self.assertEqual((body["version"], body["previous"]), ("0.8.0", "0.7.0"))
        self.assertEqual(TITLES(body["sections"]), ["Added", "Fixed"])
        self.assertEqual(body["changelog_url"], whats_new.RELEASES_URL + "0.8.0")
        self.assertEqual(set(body), {"show", "version", "previous", "upgraded_at", "sections", "changelog_url"})

    def test_hidden_when_the_upgrade_is_older_than_the_setting(self):
        self.seed(current="0.8.0", previous="0.7.0", upgraded_at=self.stamp(10))
        self.assertTrue(self.client(whats_new_days=14).get("/api/whats-new").get_json()["show"],
                        "precondition: 10 days is inside 14")
        self.assertFalse(self.client(whats_new_days=7).get("/api/whats-new").get_json()["show"])

    def test_zero_days_never_shows(self):
        self.seed(current="0.8.0", previous="0.7.0", upgraded_at=self.stamp(0))
        self.assertTrue(self.client().get("/api/whats-new").get_json()["show"], "precondition")
        self.assertFalse(self.client(whats_new_days=0).get("/api/whats-new").get_json()["show"])

    def test_default_is_14_days_and_the_range_is_0_to_365(self):
        self.assertEqual(common.WEBAPP_SETTINGS["whats_new_days"], (14, 0, 365))
        self.assertTrue(common.webapp_setting_valid("whats_new_days", 0))
        self.assertFalse(common.webapp_setting_valid("whats_new_days", 366))
        self.assertFalse(common.webapp_setting_valid("whats_new_days", -1))

    def test_fresh_install_shows_nothing(self):
        body = self.client().get("/api/whats-new").get_json()
        self.assertTrue((self.data / whats_new.STATE_NAME).exists(), "precondition: baseline written")
        self.assertFalse(body["show"])

    def test_existing_data_shows_updated_to_without_a_from(self):
        (self.data / "storage_stats.json").write_text("{}")
        body = self.client().get("/api/whats-new").get_json()
        self.assertTrue(body["show"])
        self.assertIsNone(body["previous"])

    def test_missing_changelog_hides_and_leaks_nothing(self):
        (self.app_root / "CHANGELOG.md").unlink()
        self.seed(current="0.7.0", previous=None, upgraded_at=self.stamp(1))
        res = self.client().get("/api/whats-new")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.get_json()["show"])
        self.assertNotIn(str(self.tmp), res.get_data(as_text=True))

    def test_an_error_inside_the_route_answers_hidden_without_the_exception(self):
        self.seed(current="0.7.0", previous=None, upgraded_at=self.stamp(1))
        c = self.client()
        with mock.patch.object(whats_new, "whats_new_payload", side_effect=RuntimeError("secret /tmp/x")):
            with self.assertLogs("reolapse.web", level="ERROR"):
                res = c.get("/api/whats-new")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.get_json()["show"])
        self.assertNotIn("secret", res.get_data(as_text=True))

    def test_no_login_is_needed_when_a_passcode_is_set(self):
        self.seed(current="0.7.0", previous=None, upgraded_at=self.stamp(1))
        c = self.client(config_passcode_hash="scrypt$x$y")
        self.assertEqual(c.get("/api/whats-new").status_code, 200)


class Docker(unittest.TestCase):
    def test_changelog_is_not_ignored_and_is_copied(self):
        ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("*.md", ignore, "precondition: markdown is excluded by default")
        self.assertIn("!CHANGELOG.md", ignore)
        self.assertGreater(ignore.index("!CHANGELOG.md"), ignore.index("*.md"), "the exception comes last")
        lines = [l.strip() for l in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()]
        self.assertIn("COPY CHANGELOG.md ./", lines)
        self.assertIn("COPY VERSION ./", lines, "precondition: the sibling copy line is still there")


if __name__ == "__main__":
    unittest.main()
