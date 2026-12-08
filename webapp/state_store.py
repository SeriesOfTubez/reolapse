"""SQLite-backed web state shared by every Gunicorn worker: login sessions and
the failed-login window. No Flask imports, so the routes stay thin.

Why a database and not in-process dicts: with `workers > 1` each worker is its
own process, so a session created in one would be invisible to the others, and
a brute-force guesser could spread attempts across workers to dodge the lockout.

Where the file lives (read ONCE at startup; a storage.root change made on the
Config page does not move it until the web service restarts):
  * $STATE_DIRECTORY/web-state.sqlite3 when set. The systemd unit has
    StateDirectory=reolapse, so that is /var/lib/reolapse: local disk (SQLite
    locking is unreliable on NFS/SMB, where storage.root may well be), and it
    doesn't depend on storage.root being writable (the web app deliberately
    keeps running with a bad storage.root so the Config page can fix it).
  * otherwise <storage.root>/web-state.sqlite3 (Docker: the data volume; local
    dev).

Everything here fails CLOSED: any database error raises StateStoreError, and
the caller must treat that as "not authenticated" / "can't log in", never as
"allow".
"""

import contextlib
import hashlib
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger("reolapse.web.state")

DB_NAME = "web-state.sqlite3"
SCHEMA_VERSION = 1


class StateStoreError(Exception):
    """The state database could not be opened or written."""


def state_db_path(cfg, environ=None):
    """Where this process keeps its state file (see the module docstring)."""
    env = os.environ if environ is None else environ
    # systemd may list several directories, colon separated; ours is the only one.
    state_dir = (env.get("STATE_DIRECTORY") or "").split(":")[0].strip()
    if state_dir:
        return Path(state_dir) / DB_NAME
    return Path(cfg["storage"]["root"]) / DB_NAME


def token_hash(token):
    """What is stored for a session: sha256 hex of the cookie value, so a read
    of the database file doesn't yield a usable cookie."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class StateStore:
    def __init__(self, path):
        self.path = Path(path)
        self._ready = False
        self._init_lock = threading.Lock()
        self._last_error = None

    # -- plumbing ----------------------------------------------------------

    def _fail(self, exc):
        """Log once per distinct error, then raise the fail-closed error."""
        text = f"{type(exc).__name__}: {exc}"
        if text != self._last_error:
            self._last_error = text
            log.error("web state database %s is unusable (%s); logins are "
                      "refused and protected pages stay locked until it is fixed",
                      self.path, text)
        raise StateStoreError(f"{self.path}: {exc}") from exc

    def _connect(self):
        # Fresh connection per operation, never shared across threads.
        # isolation_level=None = autocommit; transactions are explicit.
        conn = sqlite3.connect(str(self.path), timeout=5, isolation_level=None)
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init(self):
        with self._init_lock:
            if self._ready:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Pre-create the file 0600 rather than juggling os.umask (which is
            # process-wide, so other threads would be affected). SQLite gives
            # the -wal/-shm files the main database file's mode, so they follow.
            os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
            conn = self._connect()
            try:
                # WAL is persistent in the file; local disk only (see docstring).
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS sessions ("
                             "token_hash TEXT PRIMARY KEY, expires REAL NOT NULL)")
                conn.execute("CREATE TABLE IF NOT EXISTS login_attempts ("
                             "ts REAL NOT NULL)")
                if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.execute("COMMIT")
            finally:
                conn.close()
            self._ready = True

    @contextlib.contextmanager
    def _conn(self):
        try:
            if not self._ready:
                self._init()
            conn = self._connect()
        except (sqlite3.Error, OSError) as exc:
            self._fail(exc)
        try:
            yield conn
            self._last_error = None
        except (sqlite3.Error, OSError) as exc:
            self._fail(exc)
        finally:
            conn.close()

    @staticmethod
    def _write_txn(conn):
        conn.execute("BEGIN IMMEDIATE")

    def check(self):
        """Raise StateStoreError unless the database can be opened AND written.
        Callers use it to refuse before doing something irreversible (writing
        config.yaml) that they could not then finish."""
        with self._conn() as conn:
            self._write_txn(conn)
            conn.execute("COMMIT")

    # -- sessions ----------------------------------------------------------

    def add_session(self, token, ttl_seconds, now=None):
        now = time.time() if now is None else now
        with self._conn() as conn:
            self._write_txn(conn)
            try:
                conn.execute("DELETE FROM sessions WHERE expires < ?", (now,))
                conn.execute("INSERT OR REPLACE INTO sessions VALUES (?, ?)",
                             (token_hash(token), now + ttl_seconds))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def session_valid(self, token, now=None):
        now = time.time() if now is None else now
        with self._conn() as conn:
            conn.execute("DELETE FROM sessions WHERE expires < ?", (now,))
            row = conn.execute("SELECT expires FROM sessions WHERE token_hash = ?",
                               (token_hash(token),)).fetchone()
        return row is not None and row[0] >= now

    def delete_session(self, token):
        with self._conn() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))

    def clear_sessions(self):
        with self._conn() as conn:
            conn.execute("DELETE FROM sessions")

    # -- failed-login window -----------------------------------------------

    def reserve_attempt(self, max_failures, window_seconds, now=None):
        """Atomically count this login attempt against the global window.

        Returns (True, 0) and records the attempt, or (False, retry_after) when
        the window is already full. Check and insert share one BEGIN IMMEDIATE
        transaction: with N workers x M threads, a separate check-then-append
        would let a burst of parallel guesses all pass the check before any of
        them counted. The caller verifies the passcode AFTER this (scrypt is
        slow, so not inside the transaction), clears on success, and leaves
        the reservation in place on failure.
        """
        now = time.time() if now is None else now
        with self._conn() as conn:
            self._write_txn(conn)
            try:
                conn.execute("DELETE FROM login_attempts WHERE ts <= ?", (now - window_seconds,))
                count, oldest = conn.execute(
                    "SELECT COUNT(*), MIN(ts) FROM login_attempts").fetchone()
                if count >= max_failures:
                    conn.execute("COMMIT")
                    return False, int(window_seconds - (now - oldest)) + 1
                conn.execute("INSERT INTO login_attempts VALUES (?)", (now,))
                conn.execute("COMMIT")
                return True, 0
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def clear_attempts(self):
        with self._conn() as conn:
            conn.execute("DELETE FROM login_attempts")
