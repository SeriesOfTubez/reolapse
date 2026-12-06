"""Tests for the RL-1 service-user work: the sudo-free restart trigger, the
startup storage-writability check, and the storage.root note on config save
(stdlib unittest, no systemd, no network).

    python -m unittest discover -s tests -v
"""

import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import capture  # noqa: E402
import common  # noqa: E402
from webapp import app as webapp  # noqa: E402


def _no_subprocess_sudo(testcase):
    """Spy on subprocess.run AND Popen as the web app sees them; returns the
    list of every argv either was called with."""
    calls = []

    def spy_run(args, *a, **kw):
        calls.append(list(args))
        return mock.Mock(stdout="", returncode=0)

    def spy_popen(args, *a, **kw):
        calls.append(list(args))
        return mock.Mock()

    for target, fn in (("run", spy_run), ("Popen", spy_popen)):
        p = mock.patch.object(webapp.subprocess, target, side_effect=fn)
        p.start()
        testcase.addCleanup(p.stop)
    return calls


class RestartTrigger(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.trigger_dir = Path(tmp.name) / "run-reolapse"
        self.trigger_dir.mkdir()
        self.calls = _no_subprocess_sudo(self)
        # request_restart writes the trigger from a background thread. Join it
        # before the tempdir is removed (cleanups run last-in, first-out), or
        # cleanup races the write and fails with "Directory not empty".
        threads = []
        real_thread = webapp.threading.Thread

        def tracked_thread(*args, **kwargs):
            t = real_thread(*args, **kwargs)
            threads.append(t)
            return t
        patcher = mock.patch.object(webapp.threading, "Thread", side_effect=tracked_thread)
        patcher.start()
        self.addCleanup(lambda: [t.join(5) for t in threads])
        self.addCleanup(patcher.stop)
        for target, value in (
                (webapp, mock.patch.object(webapp, "RESTART_TRIGGER_DIR", self.trigger_dir)),
                (webapp, mock.patch.object(webapp, "RESTART_DELAY", 0)),
                (webapp.shutil, mock.patch.object(webapp.shutil, "which",
                                                  return_value="/usr/bin/systemctl"))):
            value.start()
            self.addCleanup(value.stop)
        cfg = {"storage": {"root": Path(tmp.name)}, "webapp": {}}
        self.client = webapp.create_app(cfg, None).test_client()

    def wait_for_trigger(self, present=True, timeout=3.0):
        import time
        end = time.time() + timeout
        trigger = self.trigger_dir / "restart"
        while time.time() < end:
            # Wait for the timestamp, not just the file: write_text creates
            # the file before it writes to it.
            if present and trigger.exists() and trigger.read_text().strip():
                return True
            if not present and not trigger.exists():
                return False
            time.sleep(0.01)
        return trigger.exists()

    def test_writes_trigger_file_and_never_uses_sudo(self):
        res = self.client.post("/api/restart")
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertTrue(body["ok"])
        self.assertIn("restarting", body["note"])
        self.assertTrue(self.wait_for_trigger(), "trigger file never appeared")
        float((self.trigger_dir / "restart").read_text().strip())   # a timestamp
        flat = [part for argv in self.calls for part in argv]
        self.assertNotIn("sudo", flat)
        self.assertTrue(all(argv[0] != "sudo" for argv in self.calls))

    def test_trigger_is_written_after_the_response_not_before(self):
        # The delay is what lets the HTTP response out before web is killed.
        real_sleep = webapp.time.sleep
        started = []

        def slow_sleep(secs):
            started.append(secs)
            real_sleep(0.2)

        with mock.patch.object(webapp, "RESTART_DELAY", 0.2), \
                mock.patch.object(webapp.time, "sleep", side_effect=slow_sleep):
            self.client.post("/api/restart")
            self.assertFalse((self.trigger_dir / "restart").exists(),
                             "trigger written synchronously, before the response")
            self.assertTrue(self.wait_for_trigger())
        self.assertIn(0.2, started)

    def test_missing_trigger_dir_is_an_error_and_writes_nothing(self):
        shutil.rmtree(self.trigger_dir)
        res = self.client.post("/api/restart")
        self.assertEqual(res.status_code, 500)
        self.assertIn("install.sh / upgrade.sh", res.get_json()["error"])
        self.assertFalse(self.trigger_dir.exists())
        self.assertFalse(self.wait_for_trigger(present=True, timeout=0.3))
        self.assertTrue(all(argv[0] != "sudo" for argv in self.calls))

    def test_no_systemctl_gives_the_docker_message(self):
        with mock.patch.object(webapp.shutil, "which", return_value=None):
            res = self.client.post("/api/restart")
        self.assertEqual(res.status_code, 500)
        self.assertIn("docker compose restart", res.get_json()["error"])
        self.assertFalse((self.trigger_dir / "restart").exists())

    def test_response_reports_capture_start_time_from_unprivileged_systemctl(self):
        def fake_run(args, *a, **kw):
            self.calls.append(list(args))
            return mock.Mock(stdout="Sat 2026-12-05 20:31:07 UTC\n", returncode=0)
        with mock.patch.object(webapp.subprocess, "run", side_effect=fake_run):
            body = self.client.post("/api/restart").get_json()
            probe = self.client.get("/api/auth?capture=1").get_json()
            plain = self.client.get("/api/auth").get_json()
        self.assertEqual(body["capture_active_since"], "Sat 2026-12-05 20:31:07 UTC")
        self.assertEqual(probe["capture_active_since"], "Sat 2026-12-05 20:31:07 UTC")
        self.assertNotIn("capture_active_since", plain)   # plain page loads skip systemctl
        show = [a for a in self.calls if a[:2] == ["systemctl", "show"]]
        self.assertTrue(show)
        self.assertNotIn("sudo", [p for a in self.calls for p in a])


@unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory modes")
class StorageWritable(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def readonly_dir(self):
        d = self.base / "ro"
        d.mkdir()
        d.chmod(0o555)
        self.addCleanup(d.chmod, 0o755)
        return d

    def test_writable_dir_is_ok_and_leaves_nothing_behind(self):
        d = self.base / "rw"
        d.mkdir()
        self.assertTrue(common.check_storage_writable(d))
        self.assertEqual(list(d.iterdir()), [])

    def test_missing_dir_is_created(self):
        d = self.base / "new" / "deeper"
        self.assertTrue(common.check_storage_writable(d))
        self.assertTrue(d.is_dir())

    def test_readonly_dir_logs_the_actionable_error(self):
        d = self.readonly_dir()
        with self.assertLogs("reolapse.storage", level="ERROR") as logs:
            ok = common.check_storage_writable(d)
        self.assertFalse(ok)
        text = logs.output[0]
        self.assertIn(str(d), text)
        self.assertIn("not writable by user", text)
        self.assertIn("re-run upgrade.sh", text)

    def _cfg_file(self, root):
        path = self.base / "config.yaml"
        path.write_text(yaml.safe_dump({"storage": {"root": str(root)}, "cameras": []}))
        return path

    def test_capture_exits_nonzero_on_unwritable_storage(self):
        d = self.readonly_dir()
        cfg = self._cfg_file(d)
        with mock.patch.object(sys, "argv", ["capture.py", "--config", str(cfg), "--loop"]), \
                mock.patch.object(capture, "loop") as loop, \
                self.assertLogs("capture", level="ERROR") as logs, \
                self.assertRaises(SystemExit) as exit_info:
            capture.main()
        self.assertEqual(exit_info.exception.code, 1)
        loop.assert_not_called()
        self.assertIn("re-run upgrade.sh", "\n".join(logs.output))
        self.assertIn(str(d), "\n".join(logs.output))

    def test_capture_proceeds_when_storage_is_writable(self):
        d = self.base / "rw"
        cfg = self._cfg_file(d)
        with mock.patch.object(sys, "argv", ["capture.py", "--config", str(cfg), "--loop"]), \
                mock.patch.object(capture, "loop") as loop:
            capture.main()
        loop.assert_called_once()

    def test_web_logs_the_error_but_keeps_running(self):
        d = self.readonly_dir()
        cfg = self._cfg_file(d)
        fake_app = mock.Mock()
        with mock.patch.object(sys, "argv", ["app.py", "--config", str(cfg)]), \
                mock.patch.object(webapp, "create_app", return_value=fake_app), \
                self.assertLogs("reolapse.web", level="ERROR") as logs:
            webapp.main()
        fake_app.run.assert_called_once()           # still serving
        self.assertIn("re-run upgrade.sh", "\n".join(logs.output))
        self.assertIn(str(d), "\n".join(logs.output))


class StorageRootNote(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"REOLINK_PASSWORD": "x"})
        env.start()
        self.addCleanup(env.stop)
        self.cfg_path = self.base / "config.yaml"
        self.cfg_path.write_text((ROOT / "config.example.yaml").read_text())
        self.on_disk = yaml.safe_load(self.cfg_path.read_text())
        self.on_disk["storage"]["root"] = "./data"
        self.cfg_path.write_text(yaml.safe_dump(self.on_disk, sort_keys=False))
        cfg = common.load_config(str(self.cfg_path))
        self.client = webapp.create_app(cfg, self.cfg_path).test_client()

    def save(self, root):
        new = yaml.safe_load(self.cfg_path.read_text())
        new["storage"]["root"] = root
        res = self.client.post("/api/config", json=new)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()["note"]

    def test_changed_root_mentions_upgrade_sh(self):
        note = self.save("/srv/lapse")
        self.assertIn("upgrade.sh", note)
        self.assertIn("REOLAPSE_REF", note)

    def test_unchanged_root_does_not(self):
        note = self.save("./data")
        self.assertNotIn("upgrade.sh", note)

    def test_backup_is_written_without_touching_metadata(self):
        # config.yaml.bak is admin-owned in a real install; copy2 would try to
        # chmod/utime it and fail for the service user. copyfile must be used.
        with mock.patch.object(webapp.shutil, "copy2", side_effect=PermissionError("nope")):
            self.save("./data")
        self.assertTrue((self.base / "config.yaml.bak").exists())


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    unittest.main()
