"""Tests for RL-2: web state out of the process (SQLite sessions + login
window), config reload across workers, config file locking, and Gunicorn
(stdlib unittest; the smoke test needs the gunicorn package and is skipped
without it).

    python -m unittest discover -s tests -v

Two `create_app` instances over the same files stand in for two Gunicorn
workers: they share nothing but the config file and the state database.
"""

import hashlib
import importlib.util
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import common  # noqa: E402
from webapp import app as webapp  # noqa: E402
from webapp import state_store  # noqa: E402

PASSCODE = "correct-horse"


def served_accent(html):
    """The accent the page was served with: index() puts the resolved name in
    <html data-accent="...">."""
    return re.search(r'<html[^>]* data-accent="([a-z]+)"', html).group(1)


def base_config(root, **webapp_extra):
    web = {"host": "127.0.0.1", "port": 8080, "accent_color": "indigo"}
    web.update(webapp_extra)
    return {
        "cameras": [{"name": "front", "host": "192.168.1.20", "channel": 0,
                     "username": "admin", "password": "${REOLINK_PASSWORD}"}],
        "capture": {"interval_seconds": 60},
        "storage": {"root": str(root)},
        "daily_video": {},
        "yearly": {},
        "webapp": web,
    }


class Env(unittest.TestCase):
    """A temp dir with config.yaml and a state dir, two 'workers' on them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir()
        self.config_path = self.tmp / "config.yaml"
        self.write_config(base_config(self.data))
        env = mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(self.state_dir),
                                           "REOLINK_PASSWORD": "x"})
        env.start()
        self.addCleanup(env.stop)
        self.db_path = self.state_dir / state_store.DB_NAME

    def write_config(self, cfg):
        self.config_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        self.bump_mtime()

    def bump_mtime(self):
        # Two writes inside one filesystem timestamp tick would look unchanged.
        st = self.config_path.stat()
        os.utime(self.config_path, ns=(st.st_atime_ns, st.st_mtime_ns + 7_000_000_000 * self._bumps()))

    _n = 0

    def _bumps(self):
        Env._n += 1
        return Env._n

    def worker(self):
        """A new app as Gunicorn would build per worker (see webapp.wsgi)."""
        return webapp.create_app(common.load_config(str(self.config_path)), self.config_path)

    def set_passcode(self, client, passcode=PASSCODE):
        res = client.post("/api/auth/passcode", json={"passcode": passcode})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))

    def cookie_of(self, client):
        cookie = client.get_cookie(webapp.SESSION_COOKIE)
        self.assertIsNotNone(cookie, "no session cookie was set")
        return cookie.value

    def client_with_cookie(self, app, value):
        c = app.test_client()
        c.set_cookie(webapp.SESSION_COOKIE, value)
        return c

    def db_rows(self, table):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(f"SELECT * FROM {table}").fetchall()
        finally:
            conn.close()

    def no_sleep(self):
        p = mock.patch.object(webapp.time, "sleep")
        p.start()
        self.addCleanup(p.stop)


class SessionsAcrossWorkers(Env):
    def test_login_logout_and_passcode_change_are_seen_by_the_other_worker(self):
        a, b = self.worker(), self.worker()
        ca = a.test_client()
        self.set_passcode(ca)                       # A sets it (and logs A's client in)
        cookie = self.cookie_of(ca)

        cb = self.client_with_cookie(b, cookie)
        # B must have picked the passcode up from disk, or it would think the
        # app is open and the check below would be vacuous.
        self.assertTrue(cb.get("/api/auth").get_json()["enabled"])
        self.assertTrue(cb.get("/api/auth").get_json()["authed"])
        self.assertEqual(cb.get("/api/config").status_code, 200)
        self.assertEqual(len(self.db_rows("sessions")), 1)   # the DB, not memory

        # Logout on B invalidates it on A.
        self.assertEqual(cb.post("/api/auth/logout").status_code, 200)
        self.assertEqual(len(self.db_rows("sessions")), 0)
        self.assertEqual(ca.get("/api/config").status_code, 401)

        # Fresh login on A, then a passcode change on A kills B's session.
        res = ca.post("/api/auth", json={"passcode": PASSCODE})
        self.assertEqual(res.status_code, 200)
        old_cookie = self.cookie_of(ca)
        cb = self.client_with_cookie(b, old_cookie)
        self.assertEqual(cb.get("/api/config").status_code, 200)
        res = ca.post("/api/auth/passcode", json={"passcode": "another-pass"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(cb.get("/api/config").status_code, 401)
        self.assertEqual(len(self.db_rows("sessions")), 1)   # only A's fresh one

    def test_raw_token_is_never_stored(self):
        a = self.worker()
        ca = a.test_client()
        self.set_passcode(ca)
        token = self.cookie_of(ca)
        blob = b""
        for suffix in ("", "-wal", "-shm"):
            f = Path(str(self.db_path) + suffix)
            if f.exists():
                blob += f.read_bytes()
        self.assertGreater(len(blob), 0)
        self.assertIn(hashlib.sha256(token.encode()).hexdigest().encode(), blob)
        self.assertNotIn(token.encode(), blob)

    def test_expiry_and_sweep(self):
        store = state_store.StateStore(self.db_path)
        store.add_session("old", 10, now=1000.0)
        self.assertTrue(store.session_valid("old", now=1005.0))
        self.assertFalse(store.session_valid("old", now=1011.0))
        self.assertEqual(self.db_rows("sessions"), [])       # swept, not just ignored

    def test_state_file_and_wal_are_mode_0600(self):
        a = self.worker()
        self.set_passcode(a.test_client())
        found = [Path(str(self.db_path) + s) for s in ("", "-wal", "-shm")
                 if Path(str(self.db_path) + s).exists()]
        self.assertIn(self.db_path, found)
        for f in found:
            self.assertEqual(f.stat().st_mode & 0o777, 0o600, f)

    def test_db_location_rules(self):
        cfg = {"storage": {"root": "/srv/timelapse"}}
        self.assertEqual(state_store.state_db_path(cfg, {"STATE_DIRECTORY": "/var/lib/reolapse"}),
                         Path("/var/lib/reolapse") / state_store.DB_NAME)
        self.assertEqual(state_store.state_db_path(cfg, {}),
                         Path("/srv/timelapse") / state_store.DB_NAME)

    def test_session_hours_setting_sets_expiry_and_cookie(self):
        cfg = base_config(self.data, session_hours=2)
        self.write_config(cfg)
        a = self.worker()
        ca = a.test_client()
        self.set_passcode(ca)
        cookie = ca.get_cookie(webapp.SESSION_COOKIE)
        self.assertEqual(cookie.max_age, 2 * 3600)
        (_h, expires), = self.db_rows("sessions")
        self.assertAlmostEqual(expires - time.time(), 2 * 3600, delta=30)

    def test_open_app_never_touches_the_database(self):
        a = self.worker()
        c = a.test_client()
        self.assertEqual(c.get("/api/auth").get_json(), {"enabled": False, "authed": False})
        self.assertEqual(c.get("/api/config").status_code, 200)   # open, as before
        self.assertFalse(self.db_path.exists())


class LoginLockout(Env):
    def test_failures_across_workers_lock_out_and_success_clears(self):
        self.no_sleep()
        self.write_config(base_config(self.data, login_max_failures=4))
        a, b = self.worker(), self.worker()
        ca, cb = a.test_client(), b.test_client()
        self.set_passcode(ca)
        ca.post("/api/auth/logout")

        bad = {"passcode": "nope-nope"}
        for client in (ca, cb, ca, cb):               # 4 failures split across workers
            self.assertEqual(client.post("/api/auth", json=bad).status_code, 401)
        self.assertEqual(len(self.db_rows("login_attempts")), 4)
        res = ca.post("/api/auth", json=bad)
        self.assertEqual(res.status_code, 429)
        self.assertGreater(res.get_json()["retry_after"], 0)
        # Locked out means locked out: the right passcode doesn't get in either.
        self.assertEqual(cb.post("/api/auth", json={"passcode": PASSCODE}).status_code, 429)
        self.assertEqual(len(self.db_rows("sessions")), 0)

        # A fresh window: three failures (below the limit), then a success
        # clears them, so three more failures still don't lock out.
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM login_attempts")
        conn.commit()
        conn.close()
        for client in (ca, cb, ca):
            self.assertEqual(client.post("/api/auth", json=bad).status_code, 401)
        self.assertEqual(len(self.db_rows("login_attempts")), 3)
        self.assertEqual(cb.post("/api/auth", json={"passcode": PASSCODE}).status_code, 200)
        self.assertEqual(self.db_rows("login_attempts"), [])
        for client in (ca, cb, ca):
            self.assertEqual(client.post("/api/auth", json=bad).status_code, 401)

    def test_limits_are_live_settings(self):
        self.no_sleep()
        a = self.worker()
        ca = a.test_client()
        self.set_passcode(ca)
        ca.post("/api/auth/logout")
        cfg = yaml.safe_load(self.config_path.read_text())      # hand-edit, hash kept
        cfg["webapp"]["login_max_failures"] = 1
        self.write_config(cfg)
        bad = {"passcode": "nope-nope"}
        self.assertEqual(ca.post("/api/auth", json=bad).status_code, 401)
        self.assertEqual(ca.post("/api/auth", json=bad).status_code, 429)

    def test_window_expiry_and_retry_after(self):
        store = state_store.StateStore(self.db_path)
        self.assertEqual(store.reserve_attempt(1, 100, now=1000.0), (True, 0))
        allowed, retry = store.reserve_attempt(1, 100, now=1040.0)
        self.assertFalse(allowed)
        self.assertEqual(retry, 61)
        self.assertEqual(store.reserve_attempt(1, 100, now=1101.0), (True, 0))  # pruned

    def test_reserve_then_verify_caps_parallel_guesses(self):
        # The slow verify is the whole point: with check-then-append, every
        # thread would pass the check while the first guesses were still being
        # verified, and verify would run M times.
        self.no_sleep()
        limit, threads_n = 3, 12
        self.write_config(base_config(self.data, login_max_failures=limit))
        apps = [self.worker(), self.worker()]
        self.set_passcode(apps[0].test_client())

        calls, lock = [], threading.Lock()
        gate = threading.Event()

        def slow_verify(passcode, stored):
            with lock:
                calls.append(passcode)
            gate.wait(0.3)
            return False

        statuses = []
        start = threading.Barrier(threads_n)

        def attempt(i):
            client = apps[i % 2].test_client()
            start.wait()
            res = client.post("/api/auth", json={"passcode": f"guess-{i}"})
            with lock:
                statuses.append(res.status_code)

        with mock.patch.object(webapp, "verify_passcode", slow_verify):
            ts = [threading.Thread(target=attempt, args=(i,)) for i in range(threads_n)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(30)
        self.assertEqual(len(statuses), threads_n)
        self.assertEqual(len(calls), limit, "verify_passcode must run exactly `limit` times")
        self.assertEqual(sorted(statuses), [401] * limit + [429] * (threads_n - limit))


class FailClosed(Env):
    def broken_state_dir(self):
        """A state directory that can't be created (a path under a regular file)."""
        blocker = self.tmp / "blocker"
        blocker.write_text("not a directory")
        bad = blocker / "state"
        p = mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(bad)})
        p.start()
        self.addCleanup(p.stop)
        return bad

    def test_unwritable_database_refuses_logins_and_locks_protected_pages(self):
        self.no_sleep()
        good = self.worker()
        self.set_passcode(good.test_client())         # passcode now in config.yaml
        bad_dir = self.broken_state_dir()
        app = self.worker()
        c = app.test_client()
        self.assertTrue(c.get("/api/auth").get_json()["enabled"])   # gate is on

        with self.assertLogs("reolapse.web.state", "ERROR") as logs:
            res = c.post("/api/auth", json={"passcode": PASSCODE})
            res2 = c.post("/api/auth", json={"passcode": PASSCODE})
        self.assertEqual((res.status_code, res2.status_code), (503, 503))
        # RL-34: the path is in the log, never in the response.
        self.assertNotIn(str(bad_dir), res.get_data(as_text=True))
        self.assertIn(str(bad_dir), "\n".join(logs.output))
        self.assertEqual(len(logs.records), 1, "the same error must be logged once")

        forged = self.client_with_cookie(app, "forged-cookie-value")
        self.assertEqual(forged.get("/api/config").status_code, 401)
        self.assertFalse(forged.get("/api/auth").get_json()["authed"])

    def test_set_passcode_returns_503_before_writing_config(self):
        self.broken_state_dir()
        before = self.config_path.read_bytes()
        app = self.worker()
        with self.assertLogs("reolapse.web.state", "ERROR"):
            res = app.test_client().post("/api/auth/passcode", json={"passcode": PASSCODE})
        self.assertEqual(res.status_code, 503)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertFalse(self.config_path.with_suffix(".yaml.bak").exists())

    def test_clearing_a_passcode_also_needs_the_database(self):
        self.set_passcode(self.worker().test_client())
        self.broken_state_dir()
        # Authenticated (session check fails closed) so clear is refused with 401,
        # and the config still carries the hash.
        app = self.worker()
        with self.assertLogs("reolapse.web.state", "ERROR"):
            res = self.client_with_cookie(app, "x").post("/api/auth/passcode", json={"clear": True})
        self.assertEqual(res.status_code, 401)
        self.assertIn("config_passcode_hash", self.config_path.read_text())


class ConfigReload(Env):
    def accent(self, client):
        return served_accent(client.get("/").get_data(as_text=True))

    def test_save_on_one_worker_reaches_the_other(self):
        a, b = self.worker(), self.worker()
        ca, cb = a.test_client(), b.test_client()
        self.assertEqual(self.accent(cb), "indigo")
        body = ca.get("/api/config").get_json()["config"]
        body["webapp"]["accent_color"] = "blue"
        with mock.patch.object(webapp, "load_config", wraps=webapp.load_config) as loads:
            res = ca.post("/api/config", json=body)
            self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
            # RL-26 shortened the note to "Saved."; the cross-worker reach is
            # what this test proves, by serving from B below.
            self.assertEqual(self.accent(ca), "blue")
            # The writer adopted its own save directly and recorded the
            # signature, so serving a request did not reload a second time.
            self.assertEqual(loads.call_count, 1)
            self.assertEqual(self.accent(cb), "blue")
            self.assertEqual(loads.call_count, 2)      # B reloaded exactly once
            self.assertEqual(self.accent(cb), "blue")
            self.assertEqual(loads.call_count, 2)

    def test_hand_edit_is_seen(self):
        b = self.worker()
        cb = b.test_client()
        self.assertEqual(self.accent(cb), "indigo")
        self.write_config(base_config(self.data, accent_color="violet"))
        self.assertEqual(self.accent(cb), "violet")

    def test_broken_edit_keeps_old_config_logs_once_and_recovers(self):
        b = self.worker()
        cb = b.test_client()
        self.write_config(base_config(self.data, accent_color="violet"))
        self.assertEqual(self.accent(cb), "violet")
        self.config_path.write_text("webapp: [unclosed\n  - nope", encoding="utf-8")
        self.bump_mtime()
        with self.assertLogs("reolapse.web", "ERROR") as logs:
            for _ in range(3):
                self.assertEqual(self.accent(cb), "violet")     # still the last good one
        self.assertEqual(len(logs.records), 1)
        self.assertIn("keeping the previous config", logs.output[0])
        # Fixing the file recovers on the next request.
        self.write_config(base_config(self.data, accent_color="blue"))
        self.assertEqual(self.accent(cb), "blue")

    def test_missing_env_var_is_a_failed_reload_not_a_crash(self):
        b = self.worker()
        cb = b.test_client()
        cfg = base_config(self.data, accent_color="violet")
        cfg["cameras"][0]["password"] = "${REOLAPSE_TEST_UNSET_VAR}"
        self.write_config(cfg)                # load_config raises SystemExit for this
        with self.assertLogs("reolapse.web", "ERROR"):
            self.assertEqual(self.accent(cb), "indigo")

    def test_static_requests_skip_the_check_but_pages_do_not(self):
        b = self.worker()
        cb = b.test_client()
        self.write_config(base_config(self.data, accent_color="violet"))
        with mock.patch.object(webapp, "_config_signature",
                               wraps=webapp._config_signature) as sig:
            cb.get("/static/does-not-exist.css")
            self.assertEqual(sig.call_count, 0)
            cb.get("/api/auth")
            self.assertGreater(sig.call_count, 0)

    def test_save_rewrites_in_place_keeping_inode_and_mode(self):
        os.chmod(self.config_path, 0o660)
        before = self.config_path.stat()
        ca = self.worker().test_client()
        body = ca.get("/api/config").get_json()["config"]
        body["webapp"]["accent_color"] = "blue"
        self.assertEqual(ca.post("/api/config", json=body).status_code, 200)
        after = self.config_path.stat()
        self.assertEqual((after.st_ino, after.st_mode & 0o777), (before.st_ino, 0o660))
        self.assertEqual(yaml.safe_load(self.config_path.read_text())["webapp"]["accent_color"], "blue")


@unittest.skipIf(common.fcntl is None, "flock is POSIX-only")
class ConfigLock(Env):
    def run_blocked(self, hold_mode, fn):
        import fcntl
        holder = open(self.config_path, "r+")
        fcntl.flock(holder.fileno(), hold_mode)
        done = threading.Event()
        t = threading.Thread(target=lambda: (fn(), done.set()))
        try:
            t.start()
            self.assertFalse(done.wait(0.4), "operation returned while the lock was held")
        finally:
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
            holder.close()
        self.assertTrue(done.wait(5), "operation did not finish after the lock was released")
        t.join()

    def test_load_config_waits_for_a_writer(self):
        import fcntl
        self.run_blocked(fcntl.LOCK_EX, lambda: common.load_config(str(self.config_path)))

    def test_writer_waits_for_a_reader(self):
        import fcntl
        self.run_blocked(fcntl.LOCK_SH,
                         lambda: common.write_config_text(self.config_path, "a: 1\n"))
        self.assertEqual(self.config_path.read_text(), "a: 1\n")

    def test_readers_do_not_block_each_other(self):
        import fcntl
        with open(self.config_path) as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_SH)
            done = threading.Event()
            threading.Thread(target=lambda: (common.load_config(str(self.config_path)),
                                             done.set())).start()
            self.assertTrue(done.wait(3))


class GunicornConf(Env):
    def load_conf(self, cfg_path):
        with mock.patch.dict(os.environ, {"REOLAPSE_CONFIG": str(cfg_path)}):
            spec = importlib.util.spec_from_file_location(
                "reolapse_gunicorn_conf", ROOT / "webapp" / "gunicorn.conf.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        return mod

    def test_conf_reads_the_config(self):
        self.write_config(base_config(self.data, host="192.168.1.20", port=9191,
                                      workers=3, threads=5))
        conf = self.load_conf(self.config_path)
        self.assertEqual(conf.bind, "192.168.1.20:9191")
        self.assertEqual((conf.workers, conf.threads, conf.worker_class),
                         (3, 5, "gthread"))
        self.assertEqual(conf.wsgi_app, "webapp.app:wsgi()")
        self.assertFalse(conf.preload_app)
        self.assertIsNone(conf.accesslog)
        self.assertEqual((conf.timeout, conf.graceful_timeout), (60, 10))
        self.assertIs(conf.control_socket_disable, True)

    def test_defaults_and_out_of_range_hand_edit_falls_back(self):
        self.write_config(base_config(self.data))
        conf = self.load_conf(self.config_path)
        self.assertEqual((conf.workers, conf.threads), (2, 8))
        self.write_config(base_config(self.data, workers=0, threads=1000))
        conf = self.load_conf(self.config_path)
        self.assertEqual((conf.workers, conf.threads), (2, 8))

    def test_validate_config_rejects_out_of_range(self):
        ok = base_config(self.data, workers=16, threads=1, session_hours=720,
                         login_max_failures=1, login_window_seconds=30)
        self.assertEqual(webapp.validate_config(ok), [])
        for key, bad in (("workers", 0), ("workers", 17), ("threads", 65),
                         ("session_hours", 0), ("session_hours", 721),
                         ("login_max_failures", 0), ("login_max_failures", 101),
                         ("login_window_seconds", 29), ("login_window_seconds", 86401),
                         ("workers", True), ("threads", "8"), ("workers", 2.5)):
            problems = webapp.validate_config(base_config(self.data, **{key: bad}))
            self.assertTrue(any(f"webapp.{key}" in p for p in problems), (key, bad, problems))

    def test_unit_and_compose_start_gunicorn_without_a_bind_address(self):
        unit = (ROOT / "deploy" / "reolapse-web.service").read_text()
        self.assertRegex(unit, r"(?m)^ExecStart=\S+/gunicorn -c webapp/gunicorn\.conf\.py$")
        self.assertIn("StateDirectory=reolapse", unit)
        self.assertNotRegex(unit, r"(?m)^ExecStart=.*(--bind|-b )")
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        self.assertEqual(compose["services"]["web"]["command"],
                         "gunicorn -c webapp/gunicorn.conf.py")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(importlib.util.find_spec("gunicorn") and common.fcntl,
                     "needs gunicorn (pip install -r requirements.txt) on POSIX")
class RealGunicornSmoke(Env):
    WORKERS = 3

    def setUp(self):
        super().setUp()
        import requests
        self.requests = requests
        self.port = _free_port()
        self.write_config(base_config(self.data, port=self.port, workers=self.WORKERS,
                                      threads=2))
        self.log_path = self.tmp / "gunicorn.log"
        self.log_file = open(self.log_path, "w")
        self.addCleanup(self.log_file.close)
        env = dict(os.environ, REOLAPSE_CONFIG=str(self.config_path),
                   STATE_DIRECTORY=str(self.state_dir), PYTHONUNBUFFERED="1")
        # cwd is NOT the repo root: the conf has to make the imports work itself.
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "gunicorn", "-c", str(ROOT / "webapp" / "gunicorn.conf.py")],
            cwd=self.tmp, env=env, stdout=self.log_file, stderr=subprocess.STDOUT)
        self.addCleanup(self.stop)
        self.base = f"http://127.0.0.1:{self.port}"
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.fail("gunicorn exited early:\n" + self.log_path.read_text())
            try:
                self.get("/api/auth")
                break
            except self.requests.ConnectionError:
                time.sleep(0.2)
        else:
            self.fail("gunicorn never came up:\n" + self.log_path.read_text())
        # Wait until every worker has booted, or "30 requests" could miss one.
        deadline = time.time() + 30
        while time.time() < deadline and self.booted() < self.WORKERS:
            time.sleep(0.2)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def log_text(self):
        return self.log_path.read_text()

    def booted(self):
        return len(set(re.findall(r"ReoLapse web v\S+ worker (\d+)", self.log_text())))

    def get(self, path, cookies=None):
        # A new connection each time: keep-alive would pin a client to one worker.
        return self.requests.get(self.base + path, cookies=cookies, timeout=10,
                                 headers={"Connection": "close"})

    def test_login_and_config_save_work_across_real_workers(self):
        self.assertEqual(self.booted(), self.WORKERS)
        # The control socket is disabled in the conf (see gunicorn.conf.py).
        self.assertNotIn("Control socket", self.log_text())
        kids = subprocess.run(["pgrep", "-P", str(self.proc.pid)], capture_output=True,
                              text=True).stdout.split()
        self.assertEqual(len(kids), self.WORKERS)

        res = self.requests.post(self.base + "/api/auth/passcode", json={"passcode": PASSCODE},
                                 timeout=10, headers={"Connection": "close"})
        self.assertEqual(res.status_code, 200, res.text)
        res = self.requests.post(self.base + "/api/auth", json={"passcode": PASSCODE},
                                 timeout=10, headers={"Connection": "close"})
        self.assertEqual(res.status_code, 200, res.text)
        cookies = {webapp.SESSION_COOKIE: res.cookies[webapp.SESSION_COOKIE]}

        for _ in range(30):
            self.assertEqual(self.get("/api/config", cookies).status_code, 200)
        self.assertEqual(self.get("/api/config").status_code, 401)   # gate really on

        body = self.get("/api/config", cookies).json()["config"]
        body["webapp"]["accent_color"] = "blue"
        res = self.requests.post(self.base + "/api/config", json=body, cookies=cookies,
                                 timeout=10, headers={"Connection": "close"})
        self.assertEqual(res.status_code, 200, res.text)
        # Keep asking until every other worker has served a request and logged
        # its own reload (the saving worker adopts directly and doesn't log
        # one). The kernel decides which worker accepts each connection, so a
        # fixed request count doesn't guarantee every worker is reached; every
        # response along the way must already show the change.
        reloaded = set()
        deadline = time.time() + 20
        requests_made = 0
        while len(reloaded) < self.WORKERS - 1 and time.time() < deadline:
            self.assertEqual(self.get("/api/config", cookies).json()["config"]
                             ["webapp"]["accent_color"], "blue")
            self.assertEqual(served_accent(self.get("/").text), "blue")
            requests_made += 2
            reloaded = set(re.findall(r"reloaded .* \(worker (\d+)\)", self.log_text()))
        self.assertGreaterEqual(len(reloaded), self.WORKERS - 1, self.log_text())
        self.assertGreaterEqual(requests_made, 2)
        self.assertEqual(self.db_path.stat().st_mode & 0o777, 0o600)

        # SIGTERM stops master and workers cleanly.
        self.proc.terminate()
        self.assertEqual(self.proc.wait(20), 0, self.log_text())


if __name__ == "__main__":
    unittest.main()
