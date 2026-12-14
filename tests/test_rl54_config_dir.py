"""Tests for RL-54: the config lives in config/, so a replaced config.yaml can't
detach a single-file bind mount and break the web Save.

    python -m unittest discover -s tests -v

Covers the lookup (common.default_config_path), the relative storage.root rule,
the write-problem reasons, the web endpoints, the startup warnings, the shared
install.sh/upgrade.sh migration (run in bash against a temp dir), and the unit.
The node side is in webapp/static/js/tests/rl54.test.js.
"""

import errno
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import build_timelapse as bt  # noqa: E402
import capture  # noqa: E402
import common  # noqa: E402
import scheduler  # noqa: E402
from test_rl45_deploy import BASH, sourceable  # noqa: E402
from test_webapp_fields import Env as WebEnv, base_config  # noqa: E402

SENTINEL = "SENTINEL-secret-path-/srv/leak"


class TempRoot(unittest.TestCase):
    """A temp install dir standing in for common.APP_ROOT."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.new = self.root / "config" / "config.yaml"
        self.legacy = self.root / "config.yaml"
        for name, value in (("APP_ROOT", self.root), ("CONFIG_DIR", self.root / "config"),
                            ("DEFAULT_CONFIG", self.new), ("LEGACY_CONFIG", self.legacy)):
            p = mock.patch.object(common, name, value)
            p.start()
            self.addCleanup(p.stop)
        common._WARNED.clear()

    def put(self, path, root_value="./data"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump({"storage": {"root": root_value}}), encoding="utf-8")


class Lookup(TempRoot):
    def test_only_the_new_file(self):
        self.put(self.new)
        self.assertEqual(common.default_config_path(), (self.new, []))

    def test_only_the_legacy_file_is_used_without_a_warning(self):
        self.put(self.legacy)
        self.assertEqual(common.default_config_path(), (self.legacy, []))

    def test_both_files_use_the_new_one_and_warn_naming_both(self):
        self.put(self.new)
        self.put(self.legacy)
        path, warnings = common.default_config_path()
        self.assertEqual(path, self.new)
        self.assertEqual(len(warnings), 1)
        self.assertIn(str(self.new), warnings[0])
        self.assertIn(str(self.legacy), warnings[0])
        self.assertIn("ignored", warnings[0])

    def test_neither_names_the_new_path_and_load_config_says_where_to_copy_it(self):
        self.assertEqual(common.default_config_path(), (self.new, []))
        with self.assertRaises(SystemExit) as cm:
            common.load_config()
        self.assertIn(str(self.new), str(cm.exception))
        self.assertIn("config/config.yaml", str(cm.exception))

    def test_an_explicit_path_bypasses_the_lookup_and_never_warns(self):
        self.put(self.new)
        self.put(self.legacy)
        other = self.root / "elsewhere.yaml"
        with self.assertNoLogs("common", "WARNING"):
            self.assertEqual(common.config_path_or_default(str(other)), other)

    def test_the_default_lookup_warns_once_per_process(self):
        self.put(self.new)
        self.put(self.legacy)
        with self.assertLogs("common", "WARNING") as cm:
            common.config_path_or_default()
            common.config_path_or_default()
        self.assertEqual(len(cm.records), 1)


class RelativeRoot(TempRoot):
    def test_a_relative_root_resolves_against_the_install_dir_not_the_config_dir(self):
        elsewhere = self.root / "elsewhere"
        self.put(elsewhere / "my.yaml", "./data")
        cfg = common.load_config(str(elsewhere / "my.yaml"))
        self.assertEqual(cfg["storage"]["root"], (self.root / "data").resolve())

    def test_the_default_config_dir_also_gives_install_dir_data(self):
        self.put(self.new, "./data")
        self.assertEqual(common.load_config()["storage"]["root"], (self.root / "data").resolve())

    def test_an_absolute_root_is_unchanged(self):
        self.put(self.new, "/srv/abs-data")
        self.assertEqual(common.load_config()["storage"]["root"], Path("/srv/abs-data"))


class WriteProblem(TempRoot):
    def setUp(self):
        super().setUp()
        self.put(self.new)

    def test_writable_is_none(self):
        self.assertIsNone(common.config_write_problem(self.new))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can write anything")
    def test_a_read_only_file_gives_the_permission_text(self):
        self.new.chmod(0o444)
        text = common.config_write_problem(self.new)
        self.assertIsNotNone(text)
        self.assertIn("can't write", text)
        self.assertIn(str(self.new), text)
        self.assertIn("chmod 660", text)
        self.assertNotIn("read-only mount", text)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can write anything")
    def test_a_read_only_bak_is_a_problem_too(self):
        bak = self.new.with_name("config.yaml.bak")
        bak.write_text("x", encoding="utf-8")
        bak.chmod(0o444)
        text = common.config_write_problem(self.new)
        self.assertIsNotNone(text)
        self.assertIn(str(bak), text)

    def test_a_read_only_mount_gives_the_read_only_text(self):
        st = mock.Mock(f_flag=os.ST_RDONLY)
        with mock.patch.object(common.os, "statvfs", return_value=st):
            text = common.config_write_problem(self.new)
        self.assertIsNotNone(text)
        self.assertIn("read-only mount", text)
        self.assertIn("edit config/config.yaml on the host", text)

    def test_the_error_texts_are_built_from_the_errno_only(self):
        ro = common.config_write_error_text(OSError(errno.EROFS, SENTINEL), self.new)
        pe = common.config_write_error_text(OSError(errno.EACCES, SENTINEL), self.new)
        self.assertIn("read-only mount", ro)
        self.assertIn("can't write", pe)
        self.assertNotIn(SENTINEL, ro + pe)
        self.assertIsNone(common.config_write_error_text(OSError(errno.EIO, SENTINEL), self.new))


class Web(WebEnv):
    def setUp(self):
        super().setUp()
        cfg = base_config(self.data)
        del cfg["webapp"]["config_passcode_hash"]
        self.write_config(cfg)
        self.app = self.client()

    def save_body(self):
        return yaml.safe_load(self.config_path.read_text(encoding="utf-8"))

    def test_get_carries_write_problem_and_warnings(self):
        data = self.app.get("/api/config").get_json()
        self.assertIn("write_problem", data)
        self.assertIsNone(data["write_problem"])
        self.assertEqual(data["config_warnings"], [])

    def test_get_reports_a_write_problem_text(self):
        with mock.patch.object(webapp_mod(), "config_write_problem", return_value="why not"):
            data = self.app.get("/api/config").get_json()
        self.assertEqual(data["write_problem"], "why not")

    def test_get_carries_the_both_files_warning_for_the_default_path_only(self):
        warn = ["Both a and b exist."]
        with mock.patch.object(webapp_mod(), "default_config_path", return_value=(self.config_path, warn)):
            # An explicit path (this temp file is not DEFAULT_CONFIG): none.
            self.assertEqual(self.app.get("/api/config").get_json()["config_warnings"], [])
            with mock.patch.object(common, "DEFAULT_CONFIG", self.config_path):
                self.assertEqual(self.app.get("/api/config").get_json()["config_warnings"], warn)

    def post(self, exc):
        body = self.save_body()
        with mock.patch.object(webapp_mod(), "write_config_text", side_effect=exc):
            return self.app.post("/api/config", json=body)

    def test_save_with_erofs_gives_the_read_only_text(self):
        res = self.post(OSError(errno.EROFS, SENTINEL))
        self.assertEqual(res.status_code, 500)
        self.assertIn("read-only mount", res.get_json()["error"])
        self.assertNotIn(SENTINEL, res.get_data(as_text=True))

    def test_save_with_eacces_gives_the_permission_text(self):
        res = self.post(OSError(errno.EACCES, SENTINEL))
        self.assertEqual(res.status_code, 500)
        self.assertIn("can't write", res.get_json()["error"])
        self.assertIn("chmod 660", res.get_json()["error"])
        self.assertNotIn(SENTINEL, res.get_data(as_text=True))

    def test_save_with_another_errno_gives_the_generic_text(self):
        res = self.post(OSError(errno.EIO, SENTINEL))
        self.assertEqual(res.status_code, 500)
        self.assertEqual(res.get_json()["error"],
                         "could not save the config file; see the web service log")
        self.assertNotIn(SENTINEL, res.get_data(as_text=True))

    def test_passcode_save_with_erofs_gives_the_read_only_text(self):
        with mock.patch.object(webapp_mod(), "write_config_text",
                               side_effect=OSError(errno.EROFS, SENTINEL)):
            res = self.app.post("/api/auth/passcode", json={"passcode": "correct-horse"})
        self.assertEqual(res.status_code, 500)
        self.assertIn("read-only mount", res.get_json()["error"])
        self.assertNotIn(SENTINEL, res.get_data(as_text=True))


def webapp_mod():
    from webapp import app as webapp
    return webapp


class StartupWarnings(TempRoot):
    """capture, the build and the scheduler each log the both-files warning."""

    def setUp(self):
        super().setUp()
        self.put(self.new)
        self.put(self.legacy)

    def assert_warning(self, cm):
        text = "\n".join(r.getMessage() for r in cm.records)
        self.assertIn(str(self.new), text)
        self.assertIn(str(self.legacy), text)

    def test_capture_main(self):
        with mock.patch.object(sys, "argv", ["capture.py"]), \
                mock.patch.object(capture, "load_startup_config", side_effect=RuntimeError("stop")) as load, \
                self.assertLogs(capture.log, "WARNING") as cm:
            with self.assertRaises(RuntimeError):
                capture.main()
        self.assertTrue(load.called, "main reached the config load")
        self.assertEqual(load.call_args[0][0], self.new)
        self.assert_warning(cm)

    def test_capture_with_an_explicit_config_is_quiet(self):
        with mock.patch.object(sys, "argv", ["capture.py", "--config", str(self.legacy)]), \
                mock.patch.object(capture, "load_startup_config", side_effect=RuntimeError("stop")) as load, \
                self.assertNoLogs(capture.log, "WARNING"):
            with self.assertRaises(RuntimeError):
                capture.main()
        self.assertTrue(load.called)

    def test_build_main(self):
        with mock.patch.object(sys, "argv", ["build_timelapse.py", "run-requests"]), \
                mock.patch.object(bt, "require_ffmpeg"), \
                mock.patch.object(bt, "cmd_run_requests") as run, \
                self.assertLogs("common", "WARNING") as cm:
            bt.main()
        self.assertTrue(run.called, "main got past load_config")
        self.assert_warning(cm)

    def test_scheduler_main(self):
        with mock.patch.object(scheduler, "wait_for", side_effect=RuntimeError("stop")) as wait, \
                self.assertLogs(scheduler.log, "WARNING") as cm:
            with self.assertRaises(RuntimeError):
                scheduler.main()
        self.assertTrue(wait.called, "main reached its loop")
        self.assert_warning(cm)


class Unit(unittest.TestCase):
    def test_the_web_unit_gets_the_config_directory_not_the_file(self):
        text = (ROOT / "deploy" / "reolapse-web.service").read_text(encoding="utf-8")
        line = [l for l in text.splitlines() if l.startswith("ReadWritePaths=")]
        self.assertEqual(len(line), 1)
        self.assertIn("-/opt/reolapse/config", line[0].split())
        self.assertNotIn("config.yaml", line[0])

    def test_no_unit_names_the_old_file_in_a_writable_path(self):
        for unit in (ROOT / "deploy").glob("*.service"):
            for l in unit.read_text(encoding="utf-8").splitlines():
                if l.startswith("ReadWritePaths="):
                    self.assertNotIn("config.yaml", l, unit.name)

    def test_compose_mounts_the_directory(self):
        text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertEqual(text.count("./config:/app/config:ro"), 3)
        self.assertNotIn("./config.yaml:", text)


class Shell(unittest.TestCase):
    """migrate_config_dir and resolve_storage_root, run from the real scripts."""

    SCRIPTS = ("install.sh", "upgrade.sh")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.dest = self.tmp / "opt"
        self.dest.mkdir()
        self.log = self.tmp / "calls.log"

    def bash(self, script, body):
        fns = sourceable(script, self.tmp)
        # sudo is a pass-through; systemctl is recorded (it is the only thing
        # stop_services_once calls). Nothing else is stubbed.
        prelude = f'''
set -euo pipefail
source "{fns}"
DEST="{self.dest}"
sudo() {{ "$@"; }}
realpath() {{ [ "$1" != -m ] || shift; [ "$1" != -- ] || shift; "{sys.executable}" -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$1"; }}
systemctl() {{ echo "systemctl $*" >> "{self.log}"; }}
'''
        return subprocess.run([BASH, "-c", prelude + body], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin"})

    def stops(self):
        return self.log.read_text().count("systemctl stop") if self.log.exists() else 0

    def write(self, rel, text):
        p = self.dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def reset(self):
        for child in self.dest.iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        if self.log.exists():
            self.log.unlink()

    def test_legacy_only_is_moved_with_the_same_inode_and_stops_services_once(self):
        for script in self.SCRIPTS:
            self.reset()
            cfg = self.write("config.yaml", "storage: {root: ./data}\n")
            bak = self.write("config.yaml.bak", "old\n")
            inodes = (cfg.stat().st_ino, bak.stat().st_ino)
            res = self.bash(script, "migrate_config_dir")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(cfg.exists() or bak.exists())
            new_cfg, new_bak = self.dest / "config/config.yaml", self.dest / "config/config.yaml.bak"
            self.assertEqual((new_cfg.stat().st_ino, new_bak.stat().st_ino), inodes)
            self.assertEqual(new_cfg.read_text(), "storage: {root: ./data}\n")
            self.assertEqual(res.stdout.count("Moved"), 2, res.stdout)
            self.assertEqual(self.stops(), 1)

    def test_new_only_moves_nothing_and_does_not_stop_services(self):
        for script in self.SCRIPTS:
            self.reset()
            new = self.write("config/config.yaml", "new\n")
            res = self.bash(script, "migrate_config_dir")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("ok: config already in", res.stdout)
            self.assertEqual(new.read_text(), "new\n")
            self.assertEqual(self.stops(), 0)

    def test_both_present_moves_nothing_overwrites_nothing_and_warns_naming_both(self):
        for script in self.SCRIPTS:
            self.reset()
            old = self.write("config.yaml", "old\n")
            new = self.write("config/config.yaml", "new\n")
            res = self.bash(script, "migrate_config_dir")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual((old.read_text(), new.read_text()), ("old\n", "new\n"))
            self.assertIn(str(old), res.stdout)
            self.assertIn(str(new), res.stdout)
            self.assertIn("is the one in use", res.stdout)
            self.assertNotIn("Moved", res.stdout)
            self.assertEqual(self.stops(), 0)

    def test_both_present_for_only_the_bak_still_moves_the_config(self):
        for script in self.SCRIPTS:
            self.reset()
            self.write("config.yaml", "old\n")
            self.write("config.yaml.bak", "old-bak\n")
            kept = self.write("config/config.yaml.bak", "new-bak\n")
            res = self.bash(script, "migrate_config_dir")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual((self.dest / "config/config.yaml").read_text(), "old\n")
            self.assertEqual(kept.read_text(), "new-bak\n")
            self.assertTrue((self.dest / "config.yaml.bak").exists())
            self.assertEqual(self.stops(), 1)

    def test_neither_is_a_noop_that_creates_the_directory(self):
        for script in self.SCRIPTS:
            self.reset()
            res = self.bash(script, "migrate_config_dir")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((self.dest / "config").is_dir())
            self.assertEqual(list((self.dest / "config").iterdir()), [])
            self.assertIn("ok: config already in", res.stdout)
            self.assertEqual(self.stops(), 0)

    def test_a_second_run_after_a_move_is_a_noop(self):
        for script in self.SCRIPTS:
            self.reset()
            self.write("config.yaml", "x\n")
            self.assertEqual(self.bash(script, "migrate_config_dir").returncode, 0)
            res = self.bash(script, "migrate_config_dir")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("ok: config already in", res.stdout)
            self.assertNotIn("Moved", res.stdout)
            self.assertEqual(self.stops(), 1, "only the first run stopped the services")

    def storage_root(self, script, value, legacy=False):
        self.write("config.yaml" if legacy else "config/config.yaml",
                   yaml.safe_dump({"storage": {"root": value}}))
        venv = self.dest / "venv/bin"
        venv.mkdir(parents=True, exist_ok=True)
        py = venv / "python"
        # A wrapper, not a symlink: a symlinked venv python loses its venv (and PyYAML).
        py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        py.chmod(0o755)
        return self.bash(script, 'resolve_storage_root; echo "ROOT=$STORAGE_ROOT"')

    def test_a_relative_root_resolves_against_the_install_dir(self):
        for script in self.SCRIPTS:
            self.reset()
            res = self.storage_root(script, "./data")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn(f"ROOT={self.dest}/data", res.stdout)
            self.assertNotIn("Could not read", res.stdout)

    def test_the_legacy_file_is_read_when_it_is_the_only_one(self):
        for script in self.SCRIPTS:
            self.reset()
            res = self.storage_root(script, "./elsewhere", legacy=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn(f"ROOT={self.dest}/elsewhere", res.stdout)

    def test_a_root_inside_the_config_directory_is_refused(self):
        for script in self.SCRIPTS:
            self.reset()
            for value in ("./config/x", "./config"):
                res = self.storage_root(script, value)
                self.assertNotEqual(res.returncode, 0, value)
                self.assertIn("config directory", res.stderr)

    def test_the_prune_list_names_the_directory_not_the_files(self):
        for script in self.SCRIPTS:
            text = (ROOT / script).read_text(encoding="utf-8")
            self.assertIn('-path "$DEST_REAL/config" \\', text)
            self.assertNotIn('-path "$DEST_REAL/config.yaml', text)

    def test_the_directory_is_set_to_2750_by_fix_config_files(self):
        for script in self.SCRIPTS:
            text = (ROOT / script).read_text(encoding="utf-8")
            self.assertIn('set_owner_mode "$dir" "$ADMIN_USER" "$SVC_GROUP" 2750', text)


if __name__ == "__main__":
    unittest.main()
