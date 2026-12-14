"""Gunicorn settings for the web app (systemd unit and Compose both run
`gunicorn -c webapp/gunicorn.conf.py` from the install directory).

Host, port, workers and threads come from the `webapp:` section of config.yaml
(REOLAPSE_CONFIG overrides the path), so there is no bind address in the unit
or Compose files. Changing any of them needs a web restart.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# `webapp.app:wsgi()` and `common` import from the install directory whatever
# the working directory is.
sys.path.insert(0, str(ROOT))
chdir = str(ROOT)

import logging  # noqa: E402
from common import config_path_or_default, load_config, webapp_setting  # noqa: E402

# One lookup for the master: the env override, else config/config.yaml (or the
# legacy file when only that exists). Logs the both-files-exist warning once.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
_config_path = str(config_path_or_default(os.environ.get("REOLAPSE_CONFIG"), logging.getLogger("gunicorn.conf")))
_cfg = load_config(_config_path)
_web = _cfg.get("webapp") or {}

bind = f"{_web.get('host', '127.0.0.1')}:{_web.get('port', 8080)}"
worker_class = "gthread"
workers = webapp_setting(_cfg, "workers")
threads = webapp_setting(_cfg, "threads")

# Tell the workers what this server was bound with (raw values from the file,
# as the Config page saves them), so a save keeps naming a pending web restart
# until one happens (app.running_baseline). Read here, in the master, because
# a worker respawned after a save would otherwise see the new values.
try:
    import json  # noqa: E402
    import yaml  # noqa: E402
    from common import read_config_text  # noqa: E402
    _raw_web = (yaml.safe_load(read_config_text(
        _config_path)) or {}).get("webapp") or {}
    os.environ["REOLAPSE_RUNNING_WEB"] = json.dumps(
        {k: _raw_web.get(k) for k in ("host", "port", "workers", "threads")})
except Exception:  # never stop the server over the restart cue
    os.environ.pop("REOLAPSE_RUNNING_WEB", None)
wsgi_app = "webapp.app:wsgi()"

# Each worker builds its own app from the file (see app.wsgi), so a worker
# restart picks up code and config cleanly and nothing is shared by fork.
preload_app = False
# Werkzeug logged every request; that is noise in the journal. Errors still log.
accesslog = None
errorlog = "-"
timeout = 60
graceful_timeout = 10
# Gunicorn 25.1+ opens a control socket (worker count, reload, shutdown via
# `gunicornc`) by default, in $XDG_RUNTIME_DIR or ~/.gunicorn/. Nothing here
# uses it; it is a management interface we don't need, and the service user's
# home is off-limits under ProtectHome=yes anyway. Off.
control_socket_disable = True
