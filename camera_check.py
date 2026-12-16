#!/usr/bin/env python3
"""test-camera: a curl-style check of what a camera ANSWERS to (RL-41).

    python camera_check.py <host-or-url> [--user NAME [--password-env VAR]]

It tries the snapshot URLs, ONVIF presence and an RTSP frame, and prints a short
pass/fail report with secrets (and, in --report/--json, the host) masked. It is
a diagnostic: a PASS on a non-Reolink camera is a data point for RL-37, not
support (capture works for Reolink devices only).

Deliberately a command-line tool and not a web endpoint: a web endpoint that
connects to a caller-supplied host and tries credentials is server-side request
forgery. Here it runs as the person at the keyboard.

SNAPSHOT_METHODS and parse_jpeg() are module-level so the capture sources of
RL-38/39/40 can import them instead of copying.
"""

import argparse
import getpass
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from urllib.parse import quote, quote_plus, urlsplit

import requests
import urllib3

import common

PROG = "test-camera"
REPORT_FORM_URL = "https://github.com/SeriesOfTubez/reolapse/issues/new?template=camera_report.yml"

# A typo'd target must not turn into a scan: one host, at most this many HTTP
# requests per run (a digest login is two requests).
MAX_REQUESTS = 30
MAX_BODY_BYTES = 8 * 1024 * 1024
BODY_PREFIX_CHARS = 60
DEFAULT_TIMEOUT = 5.0
MAX_TIMEOUT = 60.0
DEFAULT_MAX_AUTH_FAILURES = 3
NAME_COL = 46

# (label, path, auth style, source). auth "http" = Basic or Digest, whichever
# the camera's challenge asks for; "query" = credentials as the vendor's own
# query values (query_user/query_password are the parameter names).
# Every entry names where the path came from. These are what the vendor
# documents say, NOT confirmed by the maintainer on real hardware.
SNAPSHOT_METHODS = (
    {   # Hikvision ISAPI "Streaming/channels/<id>/picture" (ISAPI developer guide)
        "label": "Hikvision ISAPI",
        "path": "/ISAPI/Streaming/channels/101/picture",
        "auth": "http",
        "source": "Hikvision ISAPI developer guide (Streaming channels picture)",
    },
    {   # Dahua HTTP API reference, "Snapshot": /cgi-bin/snapshot.cgi; the
        # Amcrest HTTP API (a Dahua OEM) documents the same path.
        "label": "Dahua/Amcrest",
        "path": "/cgi-bin/snapshot.cgi",
        "auth": "http",
        "source": "Dahua HTTP API reference and Amcrest HTTP API (snapshot)",
    },
    {   # Axis VAPIX "Image request API": /axis-cgi/jpg/image.cgi
        "label": "Axis VAPIX",
        "path": "/axis-cgi/jpg/image.cgi",
        "auth": "http",
        "source": "Axis VAPIX documentation (JPEG image request)",
    },
    {   # Foscam IPCamera CGI user guide: cmd=snapPicture2, usr/pwd as query values
        "label": "Foscam CGI",
        "path": "/cgi-bin/CGIProxy.fcgi?cmd=snapPicture2",
        "auth": "query",
        "query_user": "usr",
        "query_password": "pwd",
        "source": "Foscam IPCamera CGI user guide (snapPicture2)",
    },
    # No generic fallbacks (/snapshot.jpg, /image/jpeg.cgi): no vendor document
    # could be named for them, and the RL-41 spec says to leave out unsourced paths.
)

JPEG_MAGIC = b"\xff\xd8"
_SOF_MARKERS = (0xC0, 0xC1, 0xC2)  # baseline, extended sequential, progressive

_ONVIF_BODY = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
    '<s:Body><GetSystemDateAndTime xmlns="http://www.onvif.org/ver10/device/wsdl"/>'
    "</s:Body></s:Envelope>"
)


class CapReached(Exception):
    """The per-run request cap was hit."""


class UsageError(Exception):
    """Bad usage: exit 2."""


def parse_jpeg(data):
    """(width, height) of a JPEG, or None when it is not a usable one: must start
    FF D8, reach a Start-Of-Frame marker (SOF0/1/2) and have both sizes > 0.
    Hand-parsed because Pillow is not a dependency."""
    if not data.startswith(JPEG_MAGIC):
        return None
    i, n = 2, len(data)
    while i < n:
        if data[i] != 0xFF:
            return None
        while i < n and data[i] == 0xFF:  # fill bytes
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            continue  # standalone markers carry no length
        if marker in (0xD9, 0xDA):  # EOI / start of scan before any SOF
            return None
        if i + 2 > n:
            return None
        seglen = (data[i] << 8) | data[i + 1]
        if marker in _SOF_MARKERS:
            if seglen < 8 or i + 7 > n:
                return None
            height = (data[i + 3] << 8) | data[i + 4]
            width = (data[i + 5] << 8) | data[i + 6]
            return (width, height) if width > 0 and height > 0 else None
        if seglen < 2:
            return None
        i += seglen
    return None


def _forms(text):
    return {text, quote_plus(text), quote(text, safe="")} if text else set()


_QUERY_CRED = re.compile(r"(?i)\b(user|usr|username|password|pwd|pass)=[^&\s'\"]*")
_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]*@")


class Redactor:
    """Replaces the user name and password (raw, quote_plus, quote), URL
    userinfo and credential-looking query values with ***.

    Built once from the credentials. Everything that prints (result lines,
    --report, --json, error messages) gets only a Redactor, never the
    credentials themselves."""

    def __init__(self, user, password):
        forms = _forms(password) | _forms(user)
        self._forms = sorted(forms, key=len, reverse=True)

    def __call__(self, text):
        text = str(text)
        for form in self._forms:
            text = text.replace(form, "***")
        text = _USERINFO.sub(r"\1***:***@", text)
        return _QUERY_CRED.sub(lambda m: m.group(1) + "=***", text)


def mask_host(text, host):
    if not host:
        return text
    pat = r"(?<![\w.-])" + re.escape(host) + r"(?![\w-]|\.\w)"
    return re.sub(pat, "<host>", text, flags=re.IGNORECASE)


def _netloc(host, port, scheme):
    h = f"[{host}]" if ":" in host else host
    default = {"http": 80, "https": 443}.get(scheme)
    return h if port is None or port == default else f"{h}:{port}"


def parse_target(text):
    """-> dict(kind=bare|http|rtsp, host, port, url)"""
    text = text.strip()
    try:
        if "://" in text:
            u = urlsplit(text)
            if u.scheme not in ("http", "https", "rtsp"):
                raise UsageError(f"unsupported URL scheme {u.scheme!r} (use http, https or rtsp)")
            if u.username is not None or u.password is not None:
                raise UsageError("do not put credentials in the URL: use --user and --password-env")
            kind = "rtsp" if u.scheme == "rtsp" else "http"
            host, port = u.hostname, u.port
            return {"kind": kind, "scheme": u.scheme, "host": host, "port": port, "url": text}
        u = urlsplit("//" + text)
        return {"kind": "bare", "scheme": None, "host": u.hostname, "port": u.port, "url": None}
    except ValueError as e:
        raise UsageError(f"cannot parse target: {e}") from None


class Check:
    def __init__(self, target, user, password, *, timeout, max_auth_failures,
                 verify_ssl, emit, channel=0, redact=None):
        self.t = target
        self.host = target["host"]
        # The credentials are only for requests. Output goes through self.redact.
        self.user, self.password = user, password
        self.redact = redact or Redactor(user, password)
        self.timeout = timeout
        self.max_auth_failures = max_auth_failures
        self.verify = verify_ssl
        self.emit = emit
        self.channel = channel
        self.results = []
        self.requests_made = 0
        self.auth_failures = 0
        self.stopped_for_lockout = False
        self.challenge = None  # "Digest" / "Basic" / None
        self.open_ports = {}

    # ---- recording ----
    def add(self, label, ok, detail, *, kind="info", status=None, width=None,
            height=None, nbytes=None, seconds=None):
        r = {
            "method": self.redact(label), "kind": kind, "ok": ok, "status": status,
            "width": width, "height": height, "bytes": nbytes,
            "seconds": None if seconds is None else round(seconds, 2),
            "detail": self.redact(detail),
        }
        self.results.append(r)
        self.emit(self.format_line(len(self.results), r))
        return r

    @staticmethod
    def format_line(n, r):
        verdict = {True: "PASS  ", False: "FAIL  ", None: ""}[r["ok"]] + r["detail"]
        label = r["method"]
        dots = "." * max(2, NAME_COL - len(label) - 1)
        return f"{n:>2}  {label} {dots} {verdict}"

    def _tls_note(self, scheme):
        return "; certificate not verified" if scheme == "https" and not self.verify else ""

    # ---- low-level HTTP ----
    def _http(self, method, url, *, params=None, auth=None, data=None, headers=None):
        if self.requests_made >= MAX_REQUESTS:
            raise CapReached()
        # verify=False by default: nearly every camera ships a self-signed
        # certificate, and this is a diagnostic for the one device the person at
        # the keyboard typed (same trade-off as webapp/app.py probe_reolink_ip).
        # The output says "certificate not verified" next to every https line.
        r = requests.request(  # nosemgrep: disabled-cert-validation
            method, url, params=params, auth=auth, data=data, headers=headers,
            timeout=self.timeout, verify=self.verify, allow_redirects=False,
            stream=True)
        try:
            chunks, size = [], 0
            for chunk in r.iter_content(65536):
                chunks.append(chunk)
                size += len(chunk)
                if size > MAX_BODY_BYTES:
                    break
            body = b"".join(chunks)
        finally:
            r.close()
        self.requests_made += 1 + len(r.history)
        return r, body

    def _auth_for(self):
        if not self.user:
            return None
        if self.challenge == "Digest":
            return requests.auth.HTTPDigestAuth(self.user, self.password)
        return requests.auth.HTTPBasicAuth(self.user, self.password)

    @staticmethod
    def _challenge_of(resp):
        header = resp.headers.get("WWW-Authenticate", "")
        low = header.lower()
        scheme = "Digest" if "digest" in low else "Basic" if "basic" in low else None
        m = re.search(r'realm="([^"]*)"', header)
        return scheme, (m.group(1) if m else None)

    def _body_prefix(self, body):
        text = body[:BODY_PREFIX_CHARS].decode("ascii", "replace")
        text = "".join(c if c.isprintable() else "." for c in text)
        return self.redact(text)

    def _exc_detail(self, e):
        if isinstance(e, requests.Timeout):
            return f"no answer within {self.timeout:g} s"
        if isinstance(e, requests.ConnectionError):
            return "connection failed: " + self.redact(str(e))[:120]
        return f"{type(e).__name__}: {self.redact(str(e))[:120]}"

    # ---- steps ----
    def check_port(self, port):
        t0 = time.monotonic()
        try:
            with socket.create_connection((self.host, port), timeout=self.timeout):
                pass
            ok = True
        except OSError:
            ok = False
        self.open_ports[port] = ok
        self.add(f"port {port}/tcp", None, "open" if ok else "closed",
                 seconds=time.monotonic() - t0)
        return ok

    def probe_challenge(self, base, path):
        url = base + path
        label = f"auth challenge  GET {path}"
        try:
            r, _ = self._http("GET", url)
        except CapReached:
            return self.add(label, None, "skipped (request cap reached)")
        except requests.RequestException as e:
            return self.add(label, None, self._exc_detail(e))
        scheme, realm = self._challenge_of(r)
        if scheme and not self.challenge:
            self.challenge = scheme
        text = str(r.status_code)
        if scheme:
            text += f" {scheme}" + (f' realm="{realm}"' if realm else "")
        server = r.headers.get("Server")
        if server:
            text += f"  server: {server[:40]}"
        text += self._tls_note(urlsplit(base).scheme)
        return self.add(label, None, text, status=r.status_code)

    def _login_blocked(self, label):
        if self.auth_failures >= self.max_auth_failures:
            self.stopped_for_lockout = True
            self.add(label, None,
                     f"skipped (stopped after {self.auth_failures} failed logins to avoid locking the account)")
            return True
        return False

    def try_snapshot(self, label, url, *, params=None, use_http_auth=False,
                     creds_in_query=False, reolink=False, scheme="http"):
        """One snapshot attempt. PASS needs a parseable JPEG, not a status code."""
        sends_creds = bool(self.user) and (use_http_auth or creds_in_query)
        if sends_creds and self._login_blocked(label):
            return None
        auth = self._auth_for() if (sends_creds and use_http_auth) else None
        t0 = time.monotonic()
        try:
            r, body = self._http("GET", url, params=params, auth=auth)
        except CapReached:
            return self.add(label, None, "skipped (request cap reached)", kind="snapshot")
        except requests.RequestException as e:
            return self.add(label, False, self._exc_detail(e) + self._tls_note(scheme),
                            kind="snapshot", seconds=time.monotonic() - t0)
        secs = time.monotonic() - t0
        tls = self._tls_note(scheme)
        st = r.status_code
        ctype = r.headers.get("Content-Type", "").split(";")[0] or "no content type"
        if 300 <= st < 400:
            loc = r.headers.get("Location", "")
            same = urlsplit(loc).netloc in ("", urlsplit(url).netloc)
            where = "to another host" if not same else f"to {self.redact(loc)[:80]}"
            return self.add(label, False, f"HTTP {st}, redirected {where} - not followed" + tls,
                            kind="snapshot", status=st, seconds=secs)
        dims = parse_jpeg(body) if st == 200 else None
        if dims:
            return self.add(label, True,
                            f"{st} {ctype} {dims[0]}x{dims[1]} {max(1, len(body) // 1024)} KB "
                            f"{secs:.2f} s" + tls, kind="snapshot", status=st,
                            width=dims[0], height=dims[1], nbytes=len(body), seconds=secs)
        if st in (401, 403):
            scheme_c, realm = self._challenge_of(r)
            if sends_creds:
                self.auth_failures += 1
            detail = f"HTTP {st} " + (f"{scheme_c} " if scheme_c else "") + (
                "login rejected" if sends_creds else "login required")
        elif st == 200:
            detail = f"HTTP 200, body is not a JPEG (body starts `{self._body_prefix(body)}`)"
            # Reolink answers a bad login with a JSON error body and HTTP 200.
            if reolink and sends_creds and re.search(rb"(?i)login|password|auth", body[:2000]):
                self.auth_failures += 1
        else:
            detail = f"HTTP {st}"
        return self.add(label, False, detail + tls, kind="snapshot", status=st, seconds=secs)

    def skip(self, label, why):
        return self.add(label, None, f"skipped ({why})", kind="snapshot")

    def check_onvif(self, base):
        label = "ONVIF device service"
        try:
            r, body = self._http(
                "POST", base + "/onvif/device_service", data=_ONVIF_BODY.encode(),
                headers={"Content-Type": "application/soap+xml; charset=utf-8"})
        except CapReached:
            return self.add(label, None, "skipped (request cap reached)")
        except requests.RequestException as e:
            return self.add(label, None, "no answer: " + self._exc_detail(e))
        tls = self._tls_note(urlsplit(base).scheme)
        if r.status_code == 200 and b"GetSystemDateAndTimeResponse" in body:
            return self.add(label, None, "answers (GetSystemDateAndTime)" + tls, status=200)
        return self.add(label, None, f"does not answer (HTTP {r.status_code})" + tls,
                        status=r.status_code)

    def check_rtsp(self, port):
        label = f"RTSP port {port}"
        if self.t["kind"] != "rtsp":
            return self.add(label, None, "open; no stream path given, frame not tested")
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return self.add(label, None, "open; ffmpeg not found on PATH, frame not tested")
        parts = urlsplit(self.t["url"])
        netloc = _netloc(self.host, parts.port, "rtsp")
        if self.user:
            netloc = f"{quote(self.user, safe='')}:{quote(self.password or '', safe='')}@{netloc}"
        url = parts._replace(netloc=netloc).geturl()
        cmd = [ffmpeg, "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
               "-i", url, "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
        t0 = time.monotonic()
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=self.timeout * 2)
        except subprocess.TimeoutExpired:
            return self.add(label, False, "ffmpeg timed out", kind="snapshot",
                            seconds=time.monotonic() - t0)
        except OSError as e:
            return self.add(label, None, f"could not run ffmpeg: {self.redact(str(e))[:80]}")
        secs = time.monotonic() - t0
        dims = parse_jpeg(proc.stdout) if proc.returncode == 0 else None
        if dims:
            return self.add(label, True, f"frame: {dims[0]}x{dims[1]} (ffmpeg) {secs:.2f} s",
                            kind="snapshot", width=dims[0], height=dims[1],
                            nbytes=len(proc.stdout), seconds=secs)
        err = self._body_prefix(proc.stderr[-BODY_PREFIX_CHARS:])
        return self.add(label, False, f"ffmpeg returned no frame (`{err}`)",
                        kind="snapshot", seconds=secs)

    # ---- the run ----
    def run(self):
        t = self.t
        if t["kind"] == "rtsp":
            port = t["port"] or 554
            if self.check_port(port):
                self.check_rtsp(port)
            return self.results

        if t["kind"] == "http":
            default = 443 if t["scheme"] == "https" else 80
            bases = [(t["scheme"], t["port"] or default)]
        else:
            bases = [("https", 443), ("http", 80)]
            if t["port"] and t["port"] not in (80, 443):
                bases.insert(0, ("http", t["port"]))
            elif t["port"] == 443:
                bases = [("https", 443), ("http", 80)]
        open_bases = []
        for scheme, port in bases:
            if self.check_port(port):
                open_bases.append((scheme, port))
        rtsp_open = False
        if t["kind"] == "bare" and 554 not in self.open_ports:
            rtsp_open = self.check_port(554)

        if not open_bases:
            self.add("HTTP methods", None, "skipped (no HTTP port open)")
        else:
            self._run_http(open_bases)
        if rtsp_open:
            self.check_rtsp(554)
        return self.results

    def _run_http(self, open_bases):
        def base_of(b):
            return f"{b[0]}://{_netloc(self.host, b[1], b[0])}"

        primary = base_of(open_bases[0])
        pscheme = open_bases[0][0]
        first_path = urlsplit(self.t["url"]).path if self.t["url"] else SNAPSHOT_METHODS[0]["path"]
        self.probe_challenge(primary, "/")
        self.probe_challenge(primary, first_path.split("?")[0] or "/")
        if not self.user:
            self.add("login", None, "no --user given: unauthenticated probes only")

        if self.t["url"]:
            self.try_snapshot("given URL " + urlsplit(self.t["url"]).path[:40], self.t["url"],
                              use_http_auth=True, scheme=pscheme)

        # Reolink Snap: https then http (open_bases is already in that order for bare input)
        for b in open_bases:
            label = f"Reolink Snap ({b[0]})"
            if not self.user:
                self.skip(label, "needs --user")
                continue
            params = {"cmd": "Snap", "channel": self.channel,
                      "rs": uuid.uuid4().hex[:16],
                      "user": self.user, "password": self.password}
            self.try_snapshot(label, base_of(b) + "/cgi-bin/api.cgi", params=params,
                              creds_in_query=True, reolink=True, scheme=b[0])

        if self.t["url"]:
            return  # an exact URL was given; the brand table is for bare hosts
        for m in SNAPSHOT_METHODS:
            style = "digest" if self.challenge == "Digest" and m["auth"] == "http" else (
                "basic" if m["auth"] == "http" else "query")
            label = f"{m['label']} {m['path'].split('?')[0]}"
            if self.user:
                label += f"  {style}"
            params = None
            if m["auth"] == "query" and self.user:
                params = {m["query_user"]: self.user, m["query_password"]: self.password}
            self.try_snapshot(label, primary + m["path"], params=params,
                              use_http_auth=m["auth"] == "http",
                              creds_in_query=m["auth"] == "query", scheme=pscheme)
        self.check_onvif(primary)

    # ---- summary ----
    def summary(self):
        snaps = [r for r in self.results if r["kind"] == "snapshot" and r["ok"] is not None]
        passed = [r for r in snaps if r["ok"]]
        lines = []
        if snaps:
            lines.append(f"Result: {len(passed)} of {len(snaps)} snapshot methods returned a picture."
                         + (f" First working: {passed[0]['method'].strip()}." if passed else ""))
        else:
            lines.append("Result: no snapshot method could be tried.")
        if self.stopped_for_lockout:
            lines.append(f"Stopped after {self.auth_failures} failed logins to avoid locking the account.")
        if self.requests_made >= MAX_REQUESTS:
            lines.append(f"Stopped at the {MAX_REQUESTS}-request limit.")
        return lines, bool(passed)


def build_parser():
    p = argparse.ArgumentParser(
        prog=PROG,
        description="Check what a camera answers to: snapshot URLs, ONVIF, RTSP. "
                    "Passwords are read from an environment variable or a prompt, never the command line.")
    p.add_argument("target", nargs="?", help="host/IP[:port], an http(s):// snapshot URL, or an rtsp:// URL")
    p.add_argument("--user", help="camera user name")
    p.add_argument("--password-env", metavar="VAR", help="name of an environment variable holding the password")
    p.add_argument("--camera", metavar="NAME", help="take host, channel, user and password from this camera in config/config.yaml")
    p.add_argument("--config", metavar="PATH", help="config/config.yaml to read with --camera")
    p.add_argument("--channel", type=int, default=None, help="channel (default 0, or the camera's from --camera)")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds per request (default 5, max 60)")
    p.add_argument("--max-auth-failures", type=int, default=DEFAULT_MAX_AUTH_FAILURES,
                   help="stop trying logins after this many rejected attempts (default 3)")
    p.add_argument("--verify-ssl", action="store_true", help="verify https certificates (off by default: cameras are self-signed)")
    p.add_argument("--show-host", action="store_true", help="keep the host in --report/--json output")
    p.add_argument("--report", action="store_true", help="print a Markdown block for the camera report form")
    p.add_argument("--json", action="store_true", help="print the facts as one JSON object")
    p.add_argument("-v", "--verbose", action="store_true", help="show full detail on unexpected errors")
    return p


def _resolve(args):
    """-> (target text, user, password, channel). Raises UsageError."""
    target, user, password, channel = args.target, args.user, None, args.channel
    if args.camera:
        try:
            cfg = common.load_config(args.config)
        except SystemExit as e:
            raise UsageError(str(e)) from None
        cams = [c for c in cfg.get("cameras", []) if c.get("name") == args.camera]
        if not cams:
            raise UsageError(f"no camera named {args.camera!r} in the config")
        cam = cams[0]
        target = target or cam["host"]
        user = user or cam.get("username")
        password = cam.get("password") if not args.user else None
        if channel is None:
            channel = cam.get("channel", 0)
    if not target:
        raise UsageError("give a host or URL, or use --camera NAME")
    channel = 0 if channel is None else channel
    if args.password_env:
        if not user:
            raise UsageError("--password-env needs --user")
        if args.password_env not in os.environ:
            raise UsageError(f"environment variable {args.password_env} is not set")
        password = os.environ[args.password_env]
    elif user and password is None:
        password = getpass.getpass(f"Password for {PROG}: ")
    return target, user, password, channel


def render_report(chk, version, show_host, summary_lines):
    def h(s):
        return s if show_host else mask_host(s, chk.host)
    lines = [h(Check.format_line(i + 1, r)) for i, r in enumerate(chk.results)]
    body = [
        f"**{PROG}** {version} (ReoLapse) - {platform.system()} {platform.release()}, "
        f"Python {platform.python_version()}", "", "```"]
    body += [h(f"target   {chk.host}"), ""] + lines + [""] + [h(s) for s in summary_lines] + ["```"]
    return "\n".join(body)


def render_json(chk, version, show_host, summary_lines, ok):
    def h(v):
        return v if (show_host or not isinstance(v, str)) else mask_host(v, chk.host)
    results = [{k: h(v) for k, v in r.items() if k != "kind"} for r in chk.results]
    return json.dumps({
        "version": version, "target": h(chk.host), "ok": ok,
        "summary": [h(s) for s in summary_lines], "results": results}, indent=2)


def main(argv=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if not (0 < args.timeout <= MAX_TIMEOUT):
            raise UsageError(f"--timeout must be between 0 and {MAX_TIMEOUT:g} seconds")
        if args.max_auth_failures < 1:
            raise UsageError("--max-auth-failures must be at least 1")
        if args.report and args.json:
            raise UsageError("use --report or --json, not both")
        text, user, password, channel = _resolve(args)
        target = parse_target(text)
        if not target["host"]:
            raise UsageError("no host in the target")
    except UsageError as e:
        print(f"{PROG}: error: {e}", file=sys.stderr)
        return 2
    except SystemExit as e:  # argparse
        return e.code if isinstance(e.code, int) else 2

    quiet = args.report or args.json
    out = (lambda s: None) if quiet else print
    redact = Redactor(user, password)
    try:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        chk = Check(target, user, password, timeout=args.timeout,
                    max_auth_failures=args.max_auth_failures,
                    verify_ssl=args.verify_ssl, emit=out, channel=channel, redact=redact)
        version = common.APP_VERSION
        out(f"{PROG} {version} (ReoLapse)  {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC")
        login = "user set, password set" if user else "no login (unauthenticated probes only)"
        out(f"target   {chk.host}\nlogin    {login}\n")
        chk.run()
        summary, _ = chk.summary()
        passed_any = any(r["ok"] for r in chk.results)
        if args.report:
            print(render_report(chk, version, args.show_host, summary))
        elif args.json:
            print(render_json(chk, version, args.show_host, summary, passed_any))
        else:
            out("")
            for s in summary:
                out(s)
            out("Note: ReoLapse can capture from Reolink devices only (RL-37 adds more). "
                f"Please report this camera: {REPORT_FORM_URL}")
        return 0 if passed_any else 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 1
    except Exception as e:  # never a traceback to the user
        msg = redact(f"{type(e).__name__}: {e}")
        print(f"{PROG}: unexpected error: {msg}", file=sys.stderr)
        if args.verbose:
            print(redact(traceback.format_exc()), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
