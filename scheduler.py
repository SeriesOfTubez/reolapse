#!/usr/bin/env python3
"""Portable build scheduler for container deployments.

This is the Docker equivalent of the systemd timers in deploy/: it runs the
daily build shortly after midnight, and the yearly rebuild after the daily
build on Sundays. On a Linux VM you can use the systemd units instead and skip
this process entirely.
"""

import datetime as dt
import logging
import subprocess
import sys
import time
from pathlib import Path

from common import config_path_or_default, load_config, pending_build_requests

APP = Path(__file__).resolve().parent
log = logging.getLogger("scheduler")

DAILY_AT = dt.time(0, 10)   # build yesterday's video every day at this local time
BUILD_LOCKED_EXIT = 75      # same as build_timelapse.BUILD_LOCKED_EXIT
YEARLY_WEEKDAY = 6          # 0=Mon .. 6=Sun: rebuild the yearly video this day
# How often the wait for the next timed build looks in build_requests/ (RL-45).
# Internal plumbing, like the build lock: not a setting.
REQUEST_POLL_SECONDS = 5


def run(*args):
    log.info("running build: %s", " ".join(args))
    # --wait: the 00:10 daily must not be lost because a manual or night build
    # holds the build lock at that moment.
    result = subprocess.run([sys.executable, str(APP / "build_timelapse.py"),
                             *args, "--wait"])
    if result.returncode == BUILD_LOCKED_EXIT:
        log.warning("build %s skipped: another build still held the lock after "
                    "storage.build_lock_wait_minutes", args)
    elif result.returncode != 0:
        log.error("build %s failed: exit status %s", args, result.returncode)


def run_pending_requests(load=load_config, pending=pending_build_requests, runner=None):
    """Run the builds the web app and capture queued, when there are any.
    Returns True when the runner was started. This process is the one that holds
    the GPU (docker-compose.hwaccel.yml gives the device to the scheduler only),
    so queued builds run here. Never raises: a missing config or storage must not
    stop the timed builds."""
    try:
        cfg = load()
        if not pending(cfg):
            return False
    except (Exception, SystemExit):
        log.debug("could not check the build queue", exc_info=True)
        return False
    (runner or run)("run-requests")
    return True


def wait_for(target, now=dt.datetime.now, sleep=time.sleep, check=run_pending_requests):
    """Wait until `target`, looking at the build queue every REQUEST_POLL_SECONDS."""
    while True:
        remaining = (target - now()).total_seconds()
        if remaining <= 0:
            return
        check()
        sleep(max(0.0, min(REQUEST_POLL_SECONDS, (target - now()).total_seconds())))


def next_run(now):
    target = dt.datetime.combine(now.date(), DAILY_AT)
    if target <= now:
        target += dt.timedelta(days=1)
    return target


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log.info("scheduler started; daily build at %s, yearly on weekday %d", DAILY_AT, YEARLY_WEEKDAY)
    config_path_or_default(None, log)   # logs the "two config files exist" warning once
    while True:
        now = dt.datetime.now()
        target = next_run(now)
        log.info("next daily build at %s (%.0f min)", target, (target - now).total_seconds() / 60)
        wait_for(target)
        run("daily")
        if dt.datetime.now().weekday() == YEARLY_WEEKDAY:
            run("yearly")


if __name__ == "__main__":
    main()
