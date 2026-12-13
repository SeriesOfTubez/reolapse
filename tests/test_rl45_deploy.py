"""Tests for RL-45's deployment files: the build-queue units, the GPU drop-in,
the installer/upgrader functions and the Docker pieces.

The shell functions are exercised by sourcing install.sh / upgrade.sh (minus
their final `main` call) into bash with `sudo` and a few commands replaced by
shell functions, so they run unprivileged against a temp directory. There was no
shell-level test for the existing 10-storage.conf drop-in, so this is a small
stdlib harness, not a framework.

    python -m unittest discover -s tests -v
"""

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BASH = shutil.which("bash")
SCRIPTS = ("install.sh", "upgrade.sh")


def sourceable(script, into):
    """The script's text without its final `main "$@"`, written to `into`."""
    text = (ROOT / script).read_text(encoding="utf-8").rstrip()
    assert text.endswith('main "$@"'), script
    path = into / f"{script}.fns"
    path.write_text(text[:-len('main "$@"')], encoding="utf-8")
    return path


class Units(unittest.TestCase):
    def read(self, name):
        return (ROOT / "deploy" / name).read_text(encoding="utf-8")

    def test_the_path_unit_watches_the_queue_and_starts_the_runner(self):
        text = self.read("reolapse-build.path")
        self.assertRegex(text, r"(?m)^DirectoryNotEmpty=/opt/reolapse/data/build_requests$")
        self.assertRegex(text, r"(?m)^Unit=reolapse-build\.service$")
        self.assertRegex(text, r"(?m)^MakeDirectory=yes$")
        self.assertRegex(text, r"(?m)^DirectoryMode=0750$")
        self.assertRegex(text, r"(?m)^WantedBy=multi-user\.target$")

    def test_the_service_is_the_daily_services_sandbox_running_the_queue(self):
        build, daily = self.read("reolapse-build.service"), self.read("reolapse-daily.service")
        self.assertRegex(build, r"(?m)^ExecStart=/opt/reolapse/venv/bin/python build_timelapse\.py run-requests$")
        self.assertRegex(build, r"(?m)^Type=oneshot$")

        def sandbox(text):
            return sorted(l for l in text.splitlines()
                          if re.match(r"(No|Capab|Ambient|Protect|Private|Restrict|Lock|SystemCall|ReadWrite)", l))
        self.assertEqual(sandbox(build), sandbox(daily), "same sandbox as reolapse-daily")

    def test_no_shipped_unit_has_the_gpu(self):
        """The GPU only ever arrives by drop-in, and only for the build units."""
        for unit in sorted((ROOT / "deploy").glob("*.service")):
            text = unit.read_text(encoding="utf-8")
            self.assertIn("PrivateDevices=yes", text, unit.name)
            self.assertNotIn("DeviceAllow", text, unit.name)
            self.assertNotIn("/dev/dri", text, unit.name)


class Scripts(unittest.TestCase):
    def shared_block(self, script):
        text = (ROOT / script).read_text(encoding="utf-8")
        start = text.index("# --- Service user, ownership and systemd units (RL-1)")
        end = text.index("\npreflight() {")
        return re.sub(r"\n{3,}", "\n\n", text[start:end]).strip()

    def test_the_shared_block_is_still_identical_in_both_scripts(self):
        self.assertEqual(self.shared_block("install.sh"), self.shared_block("upgrade.sh"))

    def test_only_the_build_units_are_ever_given_the_gpu(self):
        for script in SCRIPTS:
            text = (ROOT / script).read_text(encoding="utf-8")
            gpu = re.search(r"(?m)^GPU_SVC_NAMES=\(([^)]*)\)", text).group(1).split()
            self.assertEqual(sorted(gpu), ["reolapse-build", "reolapse-daily", "reolapse-yearly"], script)
            for web_or_capture in ("reolapse-web", "reolapse-capture"):
                self.assertNotIn(web_or_capture, gpu, script)
            # The only place that writes 20-vaapi.conf is the loop over GPU_SVC_NAMES.
            writers = [m.start() for m in re.finditer(r"20-vaapi\.conf", text)]
            self.assertTrue(writers)
            self.assertNotRegex(text, r"for svc in \"\$\{SVC_NAMES\[@\]\}\"; do\n\s+dir=\"\$SYSTEMD_DIR/\$svc\.service\.d\"\n"
                                      r"\s+file=\"\$dir/20-vaapi")

    def test_the_build_service_gets_the_storage_dropin_too(self):
        for script in SCRIPTS:
            text = (ROOT / script).read_text(encoding="utf-8")
            names = re.search(r"(?m)^SVC_NAMES=\(([^)]*)\)", text).group(1).split()
            self.assertIn("reolapse-build", names, script)

    def test_the_env_var_is_documented_in_each_header(self):
        for script in SCRIPTS:
            head = (ROOT / script).read_text(encoding="utf-8").split("set -euo pipefail")[0]
            self.assertIn("REOLAPSE_HW_ENCODE=yes|no", head, script)

    @unittest.skipUnless(BASH, "needs bash")
    def test_both_scripts_parse(self):
        for script in SCRIPTS:
            res = subprocess.run([BASH, "-n", str(ROOT / script)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)


@unittest.skipUnless(BASH, "needs bash")
class ShellFunctions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.systemd = self.tmp / "systemd"
        self.systemd.mkdir()

    def bash(self, script, body, env=None):
        fns = sourceable(script, self.tmp)
        prelude = f'''
set -euo pipefail
source "{fns}"
SYSTEMD_DIR="{self.systemd}"
HW_DECLINED_MARKER="{self.tmp}/declined"
sudo() {{ if [ "$1" = apt-get ]; then echo "APT $*" >> "{self.tmp}/apt.log"; touch "{self.tmp}/driver"; else "$@"; fi; }}
va_driver_present() {{ [ -e "{self.tmp}/driver" ] && [ "$1" = "${{FAKE_DRIVER:-iHD_drv_video.so}}" ]; }}
stat() {{ echo videodriver; }}
rmdir() {{ if [ "$1" = --ignore-fail-on-non-empty ]; then shift; command rmdir "$@" 2>/dev/null || true; else command rmdir "$@"; fi; }}
have() {{ [ "$1" != vainfo ]; }}
'''
        res = subprocess.run([BASH, "-c", prelude + body], capture_output=True, text=True,
                             env={"PATH": "/usr/bin:/bin", "REOLAPSE_YES": "1", **(env or {})})
        return res

    def dropins(self):
        return sorted(str(p.relative_to(self.systemd)) for p in self.systemd.rglob("20-vaapi.conf"))

    def test_the_dropin_is_generated_from_the_node_and_group_for_the_three_build_units_only(self):
        for script in SCRIPTS:
            res = self.bash(script, 'install_gpu_dropins /dev/dri/renderD129 videodriver\n')
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(self.dropins(), [
                "reolapse-build.service.d/20-vaapi.conf",
                "reolapse-daily.service.d/20-vaapi.conf",
                "reolapse-yearly.service.d/20-vaapi.conf"], script)
            want = ("[Service]\n# Written by install.sh/upgrade.sh: lets the build use the GPU (/dev/dri/renderD129).\n"
                    "PrivateDevices=no\nDevicePolicy=closed\nDeviceAllow=/dev/dri/renderD129 rw\n"
                    "SupplementaryGroups=videodriver\n")
            for unit in ("daily", "yearly", "build"):
                text = (self.systemd / f"reolapse-{unit}.service.d" / "20-vaapi.conf").read_text()
                self.assertEqual(text, want, unit)
            for other in ("web", "capture"):
                self.assertFalse((self.systemd / f"reolapse-{other}.service.d").exists(), other)
            shutil.rmtree(self.systemd)
            self.systemd.mkdir()

    def test_a_second_run_changes_nothing_and_an_empty_node_removes_the_dropins(self):
        body = 'install_gpu_dropins /dev/dri/renderD128 render\nUNITS_CHANGED=0\n' \
               'install_gpu_dropins /dev/dri/renderD128 render\necho "changed=$UNITS_CHANGED"\n'
        res = self.bash("install.sh", body)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("changed=0", res.stdout)
        self.assertIn("already current", res.stdout)
        self.assertEqual(len(self.dropins()), 3)
        res = self.bash("install.sh", 'UNITS_CHANGED=0\ninstall_gpu_dropins\necho "changed=$UNITS_CHANGED"\n')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("changed=1", res.stdout)
        self.assertEqual(self.dropins(), [], "removed when the node is gone")
        self.assertEqual([p.name for p in self.systemd.iterdir()], [], "and so are the empty directories")

    def setup_hw(self, vendor, driver=False, env=None, driver_name="iHD_drv_video.so", tty=False):
        if driver:
            (self.tmp / "driver").write_text("")
        body = f'''
find_render_node() {{ echo /dev/dri/renderD128; }}
gpu_vendor() {{ echo {vendor}; }}
can_prompt() {{ {'true' if tty else 'false'}; }}
export FAKE_DRIVER={driver_name}
setup_hw_encode
'''
        return self.bash("upgrade.sh", body, env=env)

    def test_intel_with_the_driver_gets_the_dropin(self):
        res = self.setup_hw("intel", driver=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.dropins()), 3)
        self.assertIn("SupplementaryGroups=videodriver",
                      (self.systemd / "reolapse-build.service.d" / "20-vaapi.conf").read_text())

    def test_no_means_no_dropin_and_removes_an_old_one(self):
        self.setup_hw("intel", driver=True)
        self.assertEqual(len(self.dropins()), 3)
        res = self.setup_hw("intel", driver=True, env={"REOLAPSE_HW_ENCODE": "no"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.dropins(), [])
        self.assertIn("turned off", res.stdout)

    def test_intel_without_the_driver_and_without_a_terminal_installs_nothing_and_prints_the_command(self):
        res = self.setup_hw("intel", driver=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.dropins(), [])
        self.assertFalse((self.tmp / "apt.log").exists(), "apt-get was not run")
        self.assertIn("sudo apt-get install -y intel-media-va-driver vainfo", res.stdout)
        self.assertFalse((self.tmp / "declined").exists(), "no terminal, no answer, nothing remembered")

    def test_yes_installs_the_driver_without_asking_and_writes_the_dropin(self):
        res = self.setup_hw("intel", driver=False, env={"REOLAPSE_HW_ENCODE": "yes"})
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual((self.tmp / "apt.log").read_text().strip(),
                         "APT apt-get install -y intel-media-va-driver vainfo")
        self.assertEqual(len(self.dropins()), 3)

    def test_a_remembered_no_is_not_asked_again_until_yes(self):
        (self.tmp / "declined").write_text("")
        res = self.setup_hw("intel", driver=False, tty=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("earlier run declined", res.stdout)
        self.assertEqual(self.dropins(), [])
        res = self.setup_hw("intel", driver=False, tty=True, env={"REOLAPSE_HW_ENCODE": "yes"})
        self.assertEqual(len(self.dropins()), 3)
        self.assertFalse((self.tmp / "declined").exists(), "yes clears the memory")

    def test_amd_without_a_driver_prints_the_line_and_gets_no_dropin(self):
        res = self.setup_hw("amd", driver=True, driver_name="iHD_drv_video.so")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("AMD GPU found; hardware encoding for AMD is not supported yet, using software encoding.",
                      res.stdout)
        self.assertEqual(self.dropins(), [])

    def test_amd_with_a_driver_the_user_installed_still_gets_the_dropin(self):
        res = self.setup_hw("amd", driver=True, driver_name="radeonsi_drv_video.so")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.dropins()), 3)
        self.assertNotIn("not supported yet", res.stdout)

    def test_another_vendor_prints_the_line_and_gets_no_dropin(self):
        res = self.setup_hw("other", driver=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Hardware encoding supports Intel GPUs; using software encoding.", res.stdout)
        self.assertEqual(self.dropins(), [])

    def test_no_render_node_means_nothing_is_written(self):
        res = self.bash("install.sh", 'find_render_node() { echo ""; }\nsetup_hw_encode\n')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.dropins(), [])
        self.assertIn("no GPU render node", res.stdout)

    def test_the_vendor_comes_from_sysfs(self):
        res = self.bash("install.sh", '''
vendor_of() { local id="$1"; gpu_vendor_from() { :; }; }
cat() { if [ "$1" = "/sys/class/drm/renderD128/device/vendor" ]; then echo "$FAKE_ID"; else command cat "$@"; fi; }
for id in 0x8086 0x1002 0x10de; do FAKE_ID=$id; echo "$id=$(gpu_vendor /dev/dri/renderD128)"; done
''')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.split(), ["0x8086=intel", "0x1002=amd", "0x10de=other"])

    def test_the_units_are_installed_with_the_real_storage_path(self):
        for script in SCRIPTS:
            shutil.rmtree(self.systemd)
            self.systemd.mkdir()
            res = self.bash(script, f'''
DEST="{ROOT}"
STORAGE_ROOT="/mnt/time lapse&x|y/data"
SVC_USER=svc
systemctl() {{ :; }}
install() {{ local a=(); while [ $# -gt 0 ]; do case "$1" in -m|-o|-g) shift 2;; *) a+=("$1"); shift;; esac; done; cp "${{a[@]}}"; }}
install_units
''')
            self.assertEqual(res.returncode, 0, f"{script}: {res.stderr}")
            path = (self.systemd / "reolapse-build.path").read_text()
            self.assertIn("DirectoryNotEmpty=/mnt/time lapse&x|y/data/build_requests\n", path, script)
            self.assertIn("Unit=reolapse-build.service", path)
            service = (self.systemd / "reolapse-build.service").read_text()
            self.assertIn(f"ExecStart={ROOT}/venv/bin/python build_timelapse.py run-requests", service)
            self.assertIn("\nUser=svc\n", service)
            self.assertIn("PrivateDevices=yes", service)

    def test_a_percent_in_the_storage_path_is_escaped_for_systemd(self):
        res = self.bash("install.sh", f'''
DEST="{ROOT}"
STORAGE_ROOT="/mnt/100%/data"
SVC_USER=svc
systemctl() {{ :; }}
install() {{ local a=(); while [ $# -gt 0 ]; do case "$1" in -m|-o|-g) shift 2;; *) a+=("$1"); shift;; esac; done; cp "${{a[@]}}"; }}
install_units
''')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("DirectoryNotEmpty=/mnt/100%%/data/build_requests\n",
                      (self.systemd / "reolapse-build.path").read_text())

    def test_the_queue_directory_is_created_for_the_service_user_and_left_alone_when_right(self):
        body = '''
STORAGE_ROOT="%s/data"
SVC_USER=svc; SVC_GROUP=svc
install() { echo "INSTALL $*"; mkdir -p "${@: -1}"; }
%s
ensure_build_queue_dir
'''
        res = self.bash("install.sh", body % (self.tmp, ""))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("INSTALL -d -o svc -g svc -m 0750 -- ", res.stdout)
        self.assertIn(f"{self.tmp}/data/build_requests", res.stdout)
        res = self.bash("install.sh", body % (self.tmp, 'stat() { echo "svc:svc 750"; }'))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("INSTALL", res.stdout, "already right: nothing to do")


class Docker(unittest.TestCase):
    def test_the_intel_driver_is_amd64_only_and_pinned_to_a_minor(self):
        text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("ARG TARGETARCH", text)
        m = re.search(r'if \[ "\$TARGETARCH" = "amd64" \]; then apk add --no-cache (intel-media-driver~=\d+\.\d+); fi', text)
        self.assertTrue(m, "the driver is installed in the same RUN, only on amd64")
        code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn("LIBVA_DRIVER_NAME", code, "libva picks the driver from the PCI ID")
        self.assertNotIn("mesa", code)

    def test_the_override_gives_the_device_to_the_scheduler_only(self):
        import yaml
        data = yaml.safe_load((ROOT / "docker-compose.hwaccel.yml").read_text(encoding="utf-8"))
        self.assertEqual(list(data["services"]), ["scheduler"], "never web or capture")
        sched = data["services"]["scheduler"]
        self.assertEqual(sched["devices"], ["/dev/dri/renderD128"])
        self.assertIn("REOLAPSE_RENDER_GID:?", sched["group_add"][0], "the GID is required, not defaulted")

    def test_the_base_compose_file_has_no_device(self):
        text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertNotIn("/dev/dri", text)
        self.assertNotIn("devices:", text)


if __name__ == "__main__":
    unittest.main()
