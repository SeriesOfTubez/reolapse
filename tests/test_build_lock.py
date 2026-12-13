"""Tests for the one-build-at-a-time lock (RL-22). stdlib unittest only.

Run: python -m unittest discover -s tests

Cross-process behaviour is tested with real child processes that are driven
over pipes (no sleeps as synchronisation) and a fake `ffmpeg` on PATH so the
real CLI can run on a machine without ffmpeg.
"""
import contextlib
import errno
import json
import logging
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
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
from webapp import app as webapp  # noqa: E402

TIMEOUT = 30

# A child that takes the real build_lock. Protocol over pipes:
#   child -> "ready"; parent -> "go"; child -> "acquired" | "refused";
#   if acquired: parent -> "stop" and the child releases and exits.
CHILD = r"""
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import build_timelapse as bt
cfg = {"storage": {"root": Path(sys.argv[2])}}
print("ready", flush=True)
sys.stdin.readline()
try:
    with bt.build_lock(cfg, sys.argv[3]):
        print("acquired", flush=True)
        sys.stdin.readline()
except bt.BuildLocked:
    print("refused", flush=True)
"""


class Child:
    def __init__(self, root, command="holder cmd"):
        self.proc = subprocess.Popen(
            [sys.executable, "-c", CHILD, str(ROOT), str(root), command],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        self._buf = b""
        self.expect("ready")

    def readline(self):
        fd = self.proc.stdout.fileno()
        deadline = time.monotonic() + TIMEOUT
        while b"\n" not in self._buf:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                raise AssertionError("child did not answer in time")
            chunk = os.read(fd, 4096)
            if not chunk:
                raise AssertionError("child exited without answering")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line.decode().strip()

    def expect(self, word):
        got = self.readline()
        assert got == word, f"child said {got!r}, wanted {word!r}"

    def send(self, word):
        self.proc.stdin.write(word.encode() + b"\n")

    def go(self):
        self.send("go")
        return self.readline()

    def stop(self):
        with contextlib.suppress(OSError):
            self.send("stop")
        with contextlib.suppress(OSError):
            self.proc.stdin.close()
        self.proc.wait(timeout=TIMEOUT)
        self.proc.stdout.close()

    def kill(self):
        self.proc.kill()
        self.proc.wait(timeout=TIMEOUT)
        self.proc.stdout.close()
        with contextlib.suppress(OSError):
            self.proc.stdin.close()


@unittest.skipIf(bt.fcntl is None, "needs fcntl")
class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"
        self.cfg = {"storage": {"root": self.root}}
        self.children = []
        self.addCleanup(self._reap)

    def _reap(self):
        for c in self.children:
            if c.proc.poll() is None:
                c.kill()

    def child(self, command="holder cmd"):
        c = Child(self.root, command)
        self.children.append(c)
        return c

    def hold(self, command="holder cmd"):
        c = self.child(command)
        self.assertEqual(c.go(), "acquired")
        return c

    @property
    def lock_file(self):
        return self.root / bt.BUILD_LOCK_NAME


class Contention(Base):
    def test_two_contenders_started_together_exactly_one_runs(self):
        for round_ in range(20):
            a, b = self.child("a"), self.child("b")
            a.send("go")
            b.send("go")
            results = sorted([a.readline(), b.readline()])
            self.assertEqual(results, ["acquired", "refused"], f"round {round_}")
            for c in (a, b):
                c.stop()


class Semantics(Base):
    def test_wait_gets_the_lock_when_the_holder_releases(self):
        holder = self.hold("daily --date 2026-12-05")
        seen = []

        class Release(logging.Handler):
            def emit(self, record):
                msg = record.getMessage()
                seen.append(msg)
                if "waiting for the running build" in msg:
                    holder.send("stop")      # the holder lets go only now

        handler = Release()
        bt.log.addHandler(handler)
        self.addCleanup(bt.log.removeHandler, handler)
        previous = bt.log.level
        bt.log.setLevel(logging.INFO)       # the "waiting" line is INFO
        self.addCleanup(bt.log.setLevel, previous)
        with bt.build_lock(self.cfg, "waiter", wait_seconds=10, poll_seconds=0.05):
            data = json.loads(self.lock_file.read_text())
        self.assertEqual(data["pid"], os.getpid())
        self.assertEqual(data["command"], "waiter")
        waiting = [m for m in seen if "waiting for the running build" in m]
        self.assertEqual(len(waiting), 1, seen)
        self.assertIn(f"pid {holder.proc.pid}: daily --date 2026-12-05", waiting[0])

    def test_wait_times_out_and_is_refused(self):
        holder = self.hold("daily --date 2026-12-05")
        start = time.monotonic()
        with self.assertRaises(bt.BuildLocked) as cm:
            with bt.build_lock(self.cfg, "waiter", wait_seconds=0.3, poll_seconds=0.05):
                self.fail("must not run while the lock is held")
        self.assertGreaterEqual(time.monotonic() - start, 0.3)
        self.assertEqual(cm.exception.holder["pid"], holder.proc.pid)

    def test_no_wait_is_refused_at_once_with_holder_details(self):
        holder = self.hold("yearly --year 2026")
        with self.assertRaises(bt.BuildLocked) as cm:
            with bt.build_lock(self.cfg, "x"):
                self.fail("must not run")
        self.assertEqual(cm.exception.holder["command"], "yearly --year 2026")
        self.assertEqual(cm.exception.holder["pid"], holder.proc.pid)

    def test_sigkilled_holder_frees_the_lock_immediately(self):
        holder = self.hold()
        holder.kill()
        with bt.build_lock(self.cfg, "after the crash"):
            pass
        self.assertTrue(self.lock_file.exists(), "the lock file is never deleted")

    def test_lock_fd_is_not_inheritable(self):
        real_open, seen = os.open, []

        def spy(path, *a, **kw):
            fd = real_open(path, *a, **kw)
            if Path(path) == self.lock_file:
                seen.append(fd)
            return fd

        with mock.patch("os.open", side_effect=spy):
            with bt.build_lock(self.cfg, "x"):
                self.assertEqual(len(seen), 1, "the lock file was not opened")
                self.assertIs(os.get_inheritable(seen[0]), False)

    def test_a_child_process_does_not_keep_the_lock(self):
        # The real consequence of the above: an ffmpeg that outlives the build.
        with bt.build_lock(self.cfg, "x"):
            sleeper = subprocess.Popen([sys.executable, "-c",
                                        "import sys; sys.stdin.readline()"],
                                       stdin=subprocess.PIPE)
        try:
            with bt.build_lock(self.cfg, "next"):
                pass
        finally:
            sleeper.stdin.close()
            sleeper.wait(timeout=TIMEOUT)

    def test_flock_unsupported_proceeds_with_one_warning(self):
        err = OSError(errno.ENOLCK, "No locks available")
        ran = []
        with mock.patch.object(bt.fcntl, "flock", side_effect=err):
            with self.assertLogs(bt.log, "WARNING") as logs:
                with bt.build_lock(self.cfg, "x"):
                    ran.append(True)
        self.assertEqual(ran, [True])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("build lock unsupported", logs.output[0])
        self.assertIn("ENOLCK", logs.output[0])

    def test_open_failure_fails_closed_with_exit_1_not_75(self):
        real_open = os.open

        def deny(path, *a, **kw):
            if Path(path) == self.lock_file:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_open(path, *a, **kw)

        ran = []
        with mock.patch("os.open", side_effect=deny):
            with self.assertLogs(bt.log, "ERROR") as logs:
                with self.assertRaises(SystemExit) as cm:
                    with bt.build_lock(self.cfg, "x"):
                        ran.append(True)
        self.assertEqual(cm.exception.code, 1)
        self.assertNotEqual(cm.exception.code, bt.BUILD_LOCKED_EXIT)
        self.assertEqual(ran, [])
        self.assertIn(str(self.lock_file), logs.output[0])

    def test_lock_holds_diagnostics_json(self):
        with bt.build_lock(self.cfg, "daily --date 2026-12-05"):
            data = json.loads(self.lock_file.read_text())
        self.assertEqual(set(data), {"pid", "command", "started_at"})


class Setting(unittest.TestCase):
    def test_helper_default_valid_invalid(self):
        f = common.build_lock_wait_minutes
        self.assertEqual(f({}), 360)
        self.assertEqual(f({"storage": {}}), 360)
        self.assertEqual(f({"storage": {"build_lock_wait_minutes": 90}}), 90)
        self.assertEqual(f({"storage": {"build_lock_wait_minutes": 1}}), 1)
        self.assertEqual(f({"storage": {"build_lock_wait_minutes": 1440}}), 1440)
        for bad in (0, 1441, -5, 2.5, "x", "90", True, False, [], {}):
            warned = []
            self.assertEqual(f({"storage": {"build_lock_wait_minutes": bad}},
                               warn=warned.append), 360, bad)
            self.assertEqual(len(warned), 1, bad)

    def test_validate_config_rejects_bad_values(self):
        def problems(value):
            cfg = {"storage": {"root": "./data", "build_lock_wait_minutes": value},
                   "cameras": [{"name": "front", "host": "192.168.1.20", "channel": 0,
                                "username": "admin", "password": "x"}],
                   "capture": {"interval_seconds": 60}}
            return [p for p in webapp.validate_config(cfg)
                    if "build_lock_wait_minutes" in p]
        for bad in (0, 1441, 2.5, "x", True):
            self.assertTrue(problems(bad), bad)
        for good in (1, 360, 1440):
            self.assertEqual(problems(good), [], good)


class Callers(unittest.TestCase):
    def test_scheduler_logs_warning_not_error_on_75(self):
        done = subprocess.CompletedProcess([], bt.BUILD_LOCKED_EXIT)
        with mock.patch.object(scheduler.subprocess, "run", return_value=done) as run:
            with self.assertLogs(scheduler.log, "DEBUG") as logs:
                scheduler.run("daily")
        levels = {r.levelname for r in logs.records}
        self.assertIn("WARNING", levels)
        self.assertNotIn("ERROR", levels)
        self.assertIn("--wait", run.call_args.args[0])
        self.assertEqual(scheduler.BUILD_LOCKED_EXIT, bt.BUILD_LOCKED_EXIT)

    def test_scheduler_other_failure_is_still_an_error(self):
        done = subprocess.CompletedProcess([], 1)
        with mock.patch.object(scheduler.subprocess, "run", return_value=done):
            with self.assertLogs(scheduler.log, "DEBUG") as logs:
                scheduler.run("yearly")
        self.assertIn("ERROR", {r.levelname for r in logs.records})

    def test_scheduler_passes_wait_for_yearly_too(self):
        done = subprocess.CompletedProcess([], 0)
        with mock.patch.object(scheduler.subprocess, "run", return_value=done) as run:
            scheduler.run("yearly")
        self.assertIn("--wait", run.call_args.args[0])

    def test_night_build_is_queued_not_launched(self):
        import datetime as dt
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"storage": {"root": Path(tmp)},
                   "cameras": [{"name": "front", "host": "192.0.2.20", "channel": 0,
                                "username": "admin", "password": "x"}]}
            with mock.patch.object(subprocess, "Popen") as popen:
                capture.trigger_night_build(cfg, dt.date(2026, 12, 5), "front")
            self.assertEqual(popen.call_count, 0)
            [request] = common.pending_build_requests(cfg)
            clean, problem = common.read_build_request(cfg, request)
        self.assertIsNone(problem)
        self.assertEqual((clean["kind"], clean["date"], clean["camera"], clean["source"]),
                         ("daily", "2026-12-05", "front", "capture"))

    def test_systemd_units_pass_wait(self):
        for unit in ("daily", "yearly"):
            text = (ROOT / "deploy" / f"reolapse-{unit}.service").read_text()
            lines = [l for l in text.splitlines() if l.startswith("ExecStart=")]
            self.assertEqual(len(lines), 1)
            self.assertIn(f"build_timelapse.py {unit} --wait", lines[0])

    def test_web_build_is_queued_not_launched(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "data").mkdir()
            cfg_path = tmp / "config.yaml"
            cfg_path.write_text(yaml.safe_dump({
                "cameras": [{"name": "front", "host": "192.0.2.20", "channel": 0,
                             "username": "admin", "password": "x"}],
                "capture": {"interval_seconds": 60},
                "storage": {"root": str(tmp / "data")},
                "webapp": {"host": "127.0.0.1", "port": 8080}}), encoding="utf-8")
            state = tmp / "state"
            state.mkdir()
            with mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(state)}), \
                    mock.patch.object(webapp.subprocess, "Popen") as popen:
                cfg = common.load_config(str(cfg_path))
                app = webapp.create_app(cfg, cfg_path)
                res = app.test_client().post(
                    "/api/build", json={"kind": "daily", "date": "2020-01-02"})
            self.assertEqual(res.status_code, 202, res.get_data(as_text=True))
            self.assertEqual(popen.call_count, 0)
            self.assertEqual(len(common.pending_build_requests(cfg)), 1)


FAKE_FFMPEG = "#!/bin/sh\nexit 0\n"


@unittest.skipIf(bt.fcntl is None, "needs fcntl")
class RealCli(Base):
    """The real build_timelapse.py, refused at the lock."""

    def setUp(self):
        super().setUp()
        base = self.root.parent
        self.bin = base / "bin"
        self.bin.mkdir()
        ffmpeg = self.bin / "ffmpeg"
        ffmpeg.write_text(FAKE_FFMPEG)
        ffmpeg.chmod(0o755)
        self.root.mkdir()
        self.config = base / "config.yaml"
        self.config.write_text(yaml.safe_dump({
            "cameras": [{"name": "front-yard", "host": "192.168.1.20", "channel": 0,
                         "username": "admin", "password": "x"}],
            "capture": {"interval_seconds": 60},
            "storage": {"root": str(self.root)},
            "daily_video": {}, "yearly": {}}), encoding="utf-8")
        self.status = self.root / "build_status.json"
        self.running = json.dumps({"state": "running", "kind": "daily", "label": "x",
                                   "started_epoch": 1.0, "heartbeat_epoch": 1.0})
        self.status.write_text(self.running)
        self.stale = self.root / "videos/front-yard/daily/timelapse_x"
        self.stale.mkdir(parents=True)
        (self.stale / "000001.jpg").write_bytes(b"x")
        old = time.time() - 48 * 3600
        os.utime(self.stale / "000001.jpg", (old, old))
        os.utime(self.stale, (old, old))

    def run_cli(self, *extra):
        env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        return subprocess.run(
            [sys.executable, str(ROOT / "build_timelapse.py"), "daily",
             "--date", "2020-01-02", "--config", str(self.config), *extra],
            capture_output=True, text=True, timeout=TIMEOUT, env=env, cwd=str(ROOT))

    def test_cli_is_refused_at_the_lock_and_touches_nothing(self):
        holder = self.hold("daily --date 2026-12-05 --camera front-yard")
        held_text = self.lock_file.read_text()
        res = self.run_cli()
        self.assertEqual(res.returncode, 75, res.stderr)
        self.assertIn("another build is already running", res.stderr)
        self.assertIn(f"pid {holder.proc.pid}", res.stderr)
        self.assertEqual(self.status.read_text(), self.running)
        self.assertTrue(self.stale.exists(), "stale cleanup ran despite the lock")
        self.assertEqual(self.lock_file.read_text(), held_text)
        self.assertEqual(json.loads(held_text)["pid"], holder.proc.pid)

        # Control: with the lock free the same command gets past it, and the
        # cleanup (which would have deleted the leftover above) really runs.
        holder.stop()
        self.status.write_text(json.dumps({"state": "idle"}))
        res = self.run_cli()
        self.assertNotEqual(res.returncode, 75, res.stderr)
        self.assertFalse(self.stale.exists(), res.stderr)

    def test_cli_wait_flag_is_accepted(self):
        res = self.run_cli("--wait")
        self.assertNotEqual(res.returncode, 2, res.stderr)   # 2 = argparse error

    def test_flags_before_the_subcommand_are_honoured(self):
        # argparse: a subparser's own default used to overwrite a shared flag
        # given BEFORE the subcommand, so `--wait daily` silently didn't wait
        # and `--config X daily` silently used the default config.
        env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        holder = self.hold("daily --date 2026-12-05")
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "build_timelapse.py"), "--wait",
             "--config", str(self.config), "daily", "--date", "2020-01-02"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            env=env, cwd=str(ROOT))
        try:
            seen = []
            deadline = time.monotonic() + TIMEOUT
            while time.monotonic() < deadline:
                ready, _, _ = select.select([proc.stderr], [], [], 1.0)
                if ready:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    seen.append(line)
                    if "waiting for the running build" in line:
                        break
            self.assertTrue(any("waiting for the running build" in l for l in seen),
                            "--wait before the subcommand was ignored: " + "".join(seen))
            holder.stop()
            rest = proc.communicate(timeout=TIMEOUT)[1]
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertNotEqual(proc.returncode, 75, rest)
        # --config before the subcommand was used: the stale leftover in THIS
        # config's storage root is gone (the default config has another root).
        self.assertFalse(self.stale.exists(), rest)


if __name__ == "__main__":
    unittest.main()
