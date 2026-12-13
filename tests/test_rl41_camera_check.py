"""Tests for RL-41: camera_check.py (`test-camera`). Stdlib unittest; every
server is a local http.server on 127.0.0.1 (port 0), never the network.

    python -m unittest discover -s tests -v
"""

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, quote, quote_plus, urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import camera_check as cc  # noqa: E402

PW = "p&s%s@r#t w"
USER = "ad min"
SECRET_FORMS = {PW, quote_plus(PW), quote(PW, safe=""),
                USER, quote_plus(USER), quote(USER, safe="")}


def make_jpeg(w=640, h=480, sof=0xC0):
    sof_seg = bytes([0xFF, sof, 0, 17, 8, h >> 8, h & 255, w >> 8, w & 255, 3,
                     1, 0x22, 0, 2, 0x11, 1, 3, 0x11, 1])
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    return b"\xff\xd8" + app0 + sof_seg + b"\xff\xda\x00\x02" + b"\x00" * 20 + b"\xff\xd9"


class Cam:
    """A throwaway HTTP server. fn(handler) answers; every request is recorded."""

    def __init__(self, fn):
        self.requests = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                outer.requests.append((self.command, self.path, dict(self.headers)))
                fn(self)

            do_GET = do_POST = _go

            def send(self, status=200, body=b"", headers=None):
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.target = f"127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def with_creds(self):
        """Requests that carried credentials (header or query)."""
        return [r for r in self.requests
                if "Authorization" in r[2] or re.search(r"(user|usr|pwd|password)=", r[1])]


def run(argv, env=None, stdin_pw=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
            mock.patch.dict(os.environ, env or {}):
        code = cc.main(argv)
    return code, out.getvalue(), err.getvalue()


def digest_params(header):
    return {k: q or b for k, q, b in re.findall(r'(\w+)=(?:"([^"]*)"|([^,\s]+))', header[7:])}


def jpeg_on_good_auth(user, password, scheme):
    """Handler for `scheme` ('Basic'/'Digest'): JPEG only when the login is right."""
    import base64
    realm, nonce = "cam", "abc123"

    def fn(h):
        chal = (f'Digest realm="{realm}", nonce="{nonce}", qop="auth", algorithm=MD5'
                if scheme == "Digest" else f'Basic realm="{realm}"')
        auth = h.headers.get("Authorization", "")
        ok = False
        if scheme == "Basic" and auth.startswith("Basic "):
            ok = base64.b64decode(auth[6:]).decode() == f"{user}:{password}"
        if scheme == "Digest" and auth.startswith("Digest "):
            p = digest_params(auth)
            ha1 = hashlib.md5(f"{user}:{realm}:{password}".encode()).hexdigest()
            ha2 = hashlib.md5(f"GET:{p.get('uri')}".encode()).hexdigest()
            want = hashlib.md5(
                f"{ha1}:{nonce}:{p.get('nc')}:{p.get('cnonce')}:auth:{ha2}".encode()).hexdigest()
            ok = p.get("username") == user and p.get("response") == want
        if ok:
            h.send(200, make_jpeg(), {"Content-Type": "image/jpeg"})
        else:
            h.send(401, b"no", {"WWW-Authenticate": chal})
    return fn


class JpegValidator(unittest.TestCase):
    def test_sof_variants(self):
        for sof in (0xC0, 0xC1, 0xC2):
            self.assertEqual(cc.parse_jpeg(make_jpeg(320, 200, sof)), (320, 200), hex(sof))

    def test_rejects(self):
        good = make_jpeg()
        cases = {
            "truncated before SOF": good[:12],
            "no SOF": b"\xff\xd8\xff\xe0\x00\x04ab\xff\xda\x00\x02\x00\x00\xff\xd9",
            "garbage after magic": b"\xff\xd8" + b"\x01\x02garbage",
            "not a jpeg": b'{"error": 1}',
            "empty": b"",
            "zero width": make_jpeg(0, 10),
            "zero height": make_jpeg(10, 0),
            "truncated inside SOF": good[:24],
        }
        for name, data in cases.items():
            self.assertIsNone(cc.parse_jpeg(data), name)

    def test_huge_dimensions_field(self):
        self.assertEqual(cc.parse_jpeg(make_jpeg(65535, 65535)), (65535, 65535))


class Probing(unittest.TestCase):
    def tearDown(self):
        for c in getattr(self, "cams", []):
            c.close()

    def cam(self, fn):
        self.cams = getattr(self, "cams", [])
        c = Cam(fn)
        self.cams.append(c)
        return c

    def test_reolink_snap_pass_and_reached(self):
        def fn(h):
            if "cmd=Snap" in h.path and "api.cgi" in h.path:
                h.send(200, make_jpeg(800, 600), {"Content-Type": "image/jpeg"})
            else:
                h.send(404)
        c = self.cam(fn)
        code, out, _ = run([c.target, "--user", USER, "--password-env", "PW"], {"PW": PW})
        snaps = [r for r in c.requests if "cmd=Snap" in r[1]]
        self.assertEqual(len(snaps), 1, "the Snap request must have reached the server")
        self.assertIn("Reolink Snap (http)", out)
        self.assertRegex(out, r"PASS\s+200 image/jpeg 800x600")
        self.assertEqual(code, 0)

    def test_env_var_name_not_printed(self):
        c = self.cam(lambda h: h.send(404))
        code, out, err = run([c.target, "--user", USER, "--password-env", "RL41_CAM_SECRET_VAR"],
                             {"RL41_CAM_SECRET_VAR": PW})
        self.assertIn("login    user set, password set", out, "the login line must have printed")
        self.assertNotIn("RL41_CAM_SECRET_VAR", out + err)

    def test_reolink_json_error_200_is_fail(self):
        c = self.cam(lambda h: h.send(200, b'[{"error":{"detail":"please login first"}}]',
                                      {"Content-Type": "application/json"}))
        code, out, _ = run([c.target, "--user", USER, "--password-env", "PW"], {"PW": PW})
        self.assertTrue([r for r in c.requests if "cmd=Snap" in r[1]])
        self.assertIn("body is not a JPEG", out)
        self.assertEqual(code, 1)

    def test_digest_right_and_wrong_password(self):
        c = self.cam(jpeg_on_good_auth("admin", "right", "Digest"))
        code, out, _ = run([c.target, "--user", "admin", "--password-env", "PW"], {"PW": "right"})
        self.assertEqual(code, 0, out)
        self.assertIn("Hikvision ISAPI", out)
        self.assertIn("digest", out)
        self.assertTrue(any(r[2].get("Authorization", "").startswith("Digest ") for r in c.requests))
        self.assertFalse(any(r[2].get("Authorization", "").startswith("Basic ") for r in c.requests),
                         "scheme must come from the challenge, not a guess")
        c2 = self.cam(jpeg_on_good_auth("admin", "right", "Digest"))
        code, out, _ = run([c2.target, "--user", "admin", "--password-env", "PW"], {"PW": "wrong"})
        self.assertEqual(code, 1)
        self.assertTrue(any(r[2].get("Authorization", "").startswith("Digest ") for r in c2.requests),
                        "the wrong password must have reached the server")
        self.assertIn("login rejected", out)

    def test_basic_right_and_wrong_password(self):
        c = self.cam(jpeg_on_good_auth("admin", "right", "Basic"))
        code, out, _ = run([c.target, "--user", "admin", "--password-env", "PW"], {"PW": "right"})
        self.assertEqual(code, 0, out)
        self.assertTrue(any(r[2].get("Authorization", "").startswith("Basic ") for r in c.requests))
        c2 = self.cam(jpeg_on_good_auth("admin", "right", "Basic"))
        code, out, _ = run([c2.target, "--user", "admin", "--password-env", "PW"], {"PW": "wrong"})
        self.assertEqual(code, 1)
        self.assertTrue(any("Authorization" in r[2] for r in c2.requests))

    def test_lockout_protection(self):
        c = self.cam(lambda h: h.send(401, b"no", {"WWW-Authenticate": 'Basic realm="x"'}))
        code, out, _ = run([c.target, "--user", "admin", "--password-env", "PW"], {"PW": "bad"})
        self.assertEqual(code, 1)
        authed = c.with_creds()
        self.assertEqual(len(authed), 3, "exactly --max-auth-failures authenticated requests")
        self.assertGreater(len(c.requests), len(authed), "unauthenticated probes were sent and not counted")
        self.assertIn("Stopped after 3 failed logins to avoid locking the account", out)
        code, _, _ = run([c.target, "--user", "admin", "--password-env", "PW", "--max-auth-failures", "1"],
                         {"PW": "bad"})
        self.assertEqual(len(c.with_creds()), 3 + 1)

    def test_redirect_not_followed_and_creds_never_reach_other_host(self):
        other = self.cam(lambda h: h.send(200, make_jpeg()))
        c = self.cam(lambda h: h.send(302, b"", {"Location": f"http://{other.target}/x"}))
        code, out, _ = run([c.target, "--user", "admin", "--password-env", "PW"], {"PW": "pw1"})
        self.assertEqual(other.requests, [], "redirect target must see zero requests")
        self.assertGreater(len(c.requests), 0)
        self.assertIn("not followed", out)
        self.assertEqual(code, 1)

    def test_timeout_fails_step_and_run_finishes(self):
        def slow(h):
            time.sleep(1.2)
            try:
                h.send(404)
            except OSError:
                pass
        c = self.cam(slow)
        t0 = time.monotonic()
        code, out, _ = run([c.target, "--timeout", "0.4"])
        self.assertLess(time.monotonic() - t0, 20)
        self.assertIn("no answer within 0.4 s", out)
        self.assertGreater(len(c.requests), 0)
        self.assertEqual(code, 1)

    def test_no_user_runs_unauthenticated_only(self):
        c = self.cam(lambda h: h.send(200, make_jpeg(), {"Content-Type": "image/jpeg"}))
        code, out, _ = run([c.target])
        self.assertIn("unauthenticated probes only", out)
        self.assertFalse(c.with_creds())
        self.assertEqual(code, 0)

    def test_exact_url_probed(self):
        c = self.cam(lambda h: h.send(200, make_jpeg(), {"Content-Type": "image/jpeg"}) if h.path.startswith("/my/snap") else h.send(404))
        code, out, _ = run([f"http://{c.target}/my/snap.jpg"])
        self.assertEqual(code, 0, out)
        self.assertIn("given URL /my/snap.jpg", out)

    def test_onvif_answers(self):
        def fn(h):
            if h.path == "/onvif/device_service" and h.command == "POST":
                h.send(200, b"<x:GetSystemDateAndTimeResponse/>")
            else:
                h.send(404)
        c = self.cam(fn)
        code, out, _ = run([c.target])
        self.assertTrue([r for r in c.requests if r[0] == "POST"])
        self.assertIn("answers (GetSystemDateAndTime)", out)

    def test_request_cap(self):
        c = self.cam(lambda h: h.send(404))
        with mock.patch.object(cc, "MAX_REQUESTS", 3):
            code, out, _ = run([c.target])
        self.assertLessEqual(len(c.requests), 3)
        self.assertIn("request cap reached", out)


class Masking(unittest.TestCase):
    def tearDown(self):
        for c in getattr(self, "cams", []):
            c.close()
        shutil.rmtree(getattr(self, "tmp", ""), ignore_errors=True)

    def cam(self, fn):
        self.cams = getattr(self, "cams", [])
        c = Cam(fn)
        self.cams.append(c)
        return c

    def assert_clean(self, *texts):
        for text in texts:
            for form in SECRET_FORMS:
                self.assertNotIn(form, text, f"leaked {form!r}")
            for leak in ("hunter2",):
                self.assertNotIn(leak, text)

    def echo_cam(self):
        """Echoes the login in every way a camera might: bare raw and encoded
        values, a query string, and URLs carrying other credentials."""
        # each path echoes in ONE form, short enough to survive the 60-char body prefix
        def fn(h):
            if h.path.startswith("/cgi-bin/api.cgi"):
                h.send(200, f"bad login {PW} for {USER}".encode())
            elif h.path.startswith("/ISAPI"):
                h.send(302, b"", {"Location": f"/login?user={quote_plus(USER)}&password={quote_plus(PW)}"})
            elif h.path.startswith("/cgi-bin/snapshot"):
                h.send(200, f"enc {quote_plus(PW)} {quote_plus(USER)}".encode())
            elif h.path.startswith("/axis-cgi"):
                h.send(200, f"enc {quote(PW, safe='')} {quote(USER, safe='')}".encode())
            elif h.path.startswith("/cgi-bin/CGIProxy"):
                h.send(200, b"see rtsp://bob:hunter2@h/x")
            else:
                h.send(200, b"see /a?pwd=hunter2&user=bob")
        return self.cam(fn)

    def all_modes(self, target, extra=()):
        outs = []
        for mode in ([], ["--report"], ["--json"], ["--report", "--show-host"]):
            code, out, err = run([target, "--user", USER, "--password-env", "PW", *extra, *mode], {"PW": PW})
            outs += [out, err]
        return outs

    def test_http_outcomes_never_leak(self):
        c = self.echo_cam()
        outs = self.all_modes(c.target)
        outs += self.all_modes(f"http://{c.target}/zzz")  # the given-URL step echoes a query string
        self.assertTrue([r for r in c.requests if "cmd=Snap" in r[1]], "echo path must have been reached")
        self.assert_clean(*outs)
        self.assertIn("body starts", outs[0])
        self.assertIn("pwd=***", "".join(outs))

    def test_unexpected_exception_masked_no_traceback(self):
        def boom(self):
            raise RuntimeError(f"failed for {PW} / {USER} at https://{USER}:{PW}@h/")
        with mock.patch.object(cc.Check, "run", boom):
            code, out, err = run(["192.0.2.10", "--user", USER, "--password-env", "PW"], {"PW": PW})
        self.assertEqual(code, 1)
        self.assertIn("unexpected error", err)
        self.assertNotIn("Traceback", err)
        self.assert_clean(out, err)
        with mock.patch.object(cc.Check, "run", boom):
            code, out, err = run(["192.0.2.10", "--user", USER, "--password-env", "PW", "-v"], {"PW": PW})
        self.assertIn("Traceback", err)
        self.assert_clean(out, err)

    def test_connection_error_text_masked(self):
        # nothing listens: the error text of requests embeds the URL
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        outs = self.all_modes(f"http://127.0.0.1:{port}/a?user={quote_plus(USER)}&password={quote_plus(PW)}")
        self.assert_clean(*outs)

    def test_rtsp_userinfo_rejected_and_ffmpeg_echo_masked(self):
        code, out, err = run([f"rtsp://{USER}:{PW}@192.0.2.10/s"])
        self.assertEqual(code, 2)
        self.assertNotIn(PW, err)
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        self.tmp = tempfile.mkdtemp()
        fake = Path(self.tmp) / "ffmpeg"
        fake.write_text('#!/bin/sh\nfor a in "$@"; do echo "arg $a" >&2; done\nexit 1\n')
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        try:
            with mock.patch.object(cc.shutil, "which", return_value=str(fake)):
                outs = self.all_modes(f"rtsp://127.0.0.1:{srv.getsockname()[1]}/stream")
        finally:
            srv.close()
        self.assertIn("ffmpeg returned no frame", outs[0], "fake ffmpeg must have run")
        self.assert_clean(*outs)

    def test_masking_functions_directly(self):
        m = cc.Redactor(USER, PW)
        self.assertEqual(m(f"x={PW}"), "x=***")
        self.assertEqual(m(f"x={quote_plus(PW)}"), "x=***")
        self.assertEqual(m(f"x={quote(PW, safe='')}"), "x=***")
        self.assertEqual(m(f"u {USER} {quote_plus(USER)}"), "u *** ***")
        self.assertEqual(m("rtsp://bob:zz@h/x"), "rtsp://***:***@h/x")
        self.assertEqual(m("/a?usr=bob&pwd=zz&cmd=1"), "/a?usr=***&pwd=***&cmd=1")
        self.assertEqual(cc.Redactor(None, None)("plain"), "plain")

    def test_host_masking(self):
        c = self.cam(lambda h: h.send(200, make_jpeg(), {"Content-Type": "image/jpeg"}))
        _, out, _ = run([c.target, "--report"])
        self.assertNotIn("127.0.0.1", out)
        self.assertIn("<host>", out)
        _, out, _ = run([c.target, "--json"])
        self.assertNotIn("127.0.0.1", out)
        self.assertEqual(json.loads(out)["results"][0]["method"].count("port"), 1)
        _, out, _ = run([c.target, "--report", "--show-host"])
        self.assertNotIn("<host>", out)
        _, out, _ = run([c.target, "--json", "--show-host"])
        self.assertIn("127.0.0.1", out)
        _, human, _ = run([c.target])
        self.assertIn("127.0.0.1", human)

    def test_json_shape(self):
        c = self.cam(lambda h: h.send(200, make_jpeg(10, 20), {"Content-Type": "image/jpeg"}))
        _, out, _ = run([c.target, "--json"])
        d = json.loads(out)
        self.assertIn("version", d)
        self.assertEqual(set(d["results"][0]), {"method", "ok", "status", "width", "height",
                                                "bytes", "seconds", "detail"})
        passed = [r for r in d["results"] if r["ok"]]
        self.assertTrue(passed)
        self.assertEqual((passed[0]["width"], passed[0]["height"]), (10, 20))


class UsageAndConfig(unittest.TestCase):
    def test_password_env_unset_exit_2(self):
        env = {k: v for k, v in os.environ.items() if k != "RL41_NOPE"}
        with mock.patch.dict(os.environ, env, clear=True):
            code, _, err = run(["192.0.2.10", "--user", "a", "--password-env", "RL41_NOPE"])
        self.assertEqual(code, 2)
        self.assertIn("RL41_NOPE is not set", err)

    def test_no_password_flag(self):
        code, _, err = run(["192.0.2.10", "--user", "a", "--password", "x"])
        self.assertEqual(code, 2)
        self.assertNotIn("--password ", cc.build_parser().format_help().replace("--password-env", ""))

    def test_getpass_used_when_user_without_env(self):
        c = Cam(lambda h: h.send(404))
        try:
            with mock.patch.object(cc.getpass, "getpass", return_value="typed") as gp:
                code, out, err = run([c.target, "--user", "admin"])
            gp.assert_called_once()
            self.assertTrue(c.with_creds(), "the typed password must have been used")
        finally:
            c.close()

    def test_bad_usage_exit_2(self):
        for argv in ([], ["--timeout", "0", "h"], ["--timeout", "61", "h"], ["h", "--report", "--json"],
                     ["ftp://h"], ["--password-env", "X", "h"], ["h", "--max-auth-failures", "0"]):
            code, _, _ = run(argv)
            self.assertEqual(code, 2, argv)

    def test_camera_from_config(self):
        c = Cam(jpeg_on_good_auth("admin", "s3cret", "Basic"))
        tmp = tempfile.mkdtemp()
        try:
            cfg = Path(tmp) / "config.yaml"
            cfg.write_text(yaml.safe_dump({
                "storage": {"root": "data"},
                "cameras": [{"name": "yard", "host": c.target, "channel": 0,
                             "username": "admin", "password": "${RL41_CAMPW}"}]}))
            code, out, _ = run(["--camera", "yard", "--config", str(cfg)], {"RL41_CAMPW": "s3cret"})
            self.assertEqual(code, 0, out)
            self.assertTrue(c.with_creds())
            code, _, err = run(["--camera", "nope", "--config", str(cfg)], {"RL41_CAMPW": "s3cret"})
            self.assertEqual(code, 2)
            self.assertIn("no camera named", err)
        finally:
            c.close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_rtsp_without_ffmpeg_reported_and_continues(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        try:
            with mock.patch.object(cc.shutil, "which", return_value=None):
                code, out, _ = run([f"rtsp://127.0.0.1:{srv.getsockname()[1]}/s"])
        finally:
            srv.close()
        self.assertIn("ffmpeg not found on PATH", out)
        self.assertEqual(code, 1)

    def test_rtsp_fake_ffmpeg_frame_passes(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        tmp = tempfile.mkdtemp()
        try:
            (Path(tmp) / "frame.jpg").write_bytes(make_jpeg(1920, 1080))
            fake = Path(tmp) / "ffmpeg"
            fake.write_text(f"#!/bin/sh\ncat {tmp}/frame.jpg\n")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            with mock.patch.object(cc.shutil, "which", return_value=str(fake)):
                code, out, _ = run([f"rtsp://127.0.0.1:{srv.getsockname()[1]}/s"])
        finally:
            srv.close()
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIn("frame: 1920x1080", out)
        self.assertEqual(code, 0)

    @unittest.skipUnless(shutil.which("ffmpeg"), "SKIPPED: real ffmpeg is not installed here, "
                         "so the real-ffmpeg RTSP path is untested")
    def test_real_ffmpeg_present(self):
        self.assertTrue(shutil.which("ffmpeg"))


class DocsAndForm(unittest.TestCase):
    def test_issue_form(self):
        form = yaml.safe_load((ROOT / ".github/ISSUE_TEMPLATE/camera_report.yml").read_text())
        self.assertEqual(form["labels"], ["camera-report"])
        self.assertTrue(form["title"].startswith("[Camera report]"))
        fields = {b["id"]: b for b in form["body"] if "id" in b}
        for req in ("make", "model", "report"):
            self.assertTrue(fields[req]["validations"]["required"], req)
        self.assertEqual(fields["report"]["attributes"]["render"], "text")
        self.assertFalse(fields["firmware"].get("validations", {}).get("required"))
        intro = next(b for b in form["body"] if b["type"] == "markdown")["attributes"]["value"]
        self.assertIn("--report", intro)
        self.assertIn("camera_check.py", intro)
        text = json.dumps(form)
        for word in ("snapshot URL", "RTSP", "ONVIF", "Snap"):
            self.assertIn(word, text)
        cfg = yaml.safe_load((ROOT / ".github/ISSUE_TEMPLATE/config.yml").read_text())
        self.assertFalse(cfg["blank_issues_enabled"])

    def test_links_resolve(self):
        self.assertTrue((ROOT / "wiki/Camera-Compatibility.md").exists())
        self.assertIn("(Camera-Compatibility)", (ROOT / "wiki/Home.md").read_text())
        readme = (ROOT / "README.md").read_text()
        self.assertIn("Camera-Compatibility", readme)
        self.assertIn("camera_report.yml", readme)
        self.assertIn("camera_report.yml", cc.REPORT_FORM_URL)

    def test_wiki_matches_table(self):
        wiki = (ROOT / "wiki/Camera-Compatibility.md").read_text()
        for m in cc.SNAPSHOT_METHODS:
            self.assertIn(m["path"], wiki)
        self.assertIn("Reolink devices only", wiki)
        self.assertIn("not confirmed by the maintainer", wiki)

    def test_every_method_has_source(self):
        for m in cc.SNAPSHOT_METHODS:
            self.assertTrue(m["source"])


if __name__ == "__main__":
    unittest.main()
