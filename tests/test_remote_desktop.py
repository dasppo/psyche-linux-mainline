# SPDX-License-Identifier: GPL-3.0-only
import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REMOTE = ROOT / "nura_pmaports/rootfs/desktops/kde/remote-desktop"
SERVER = REMOTE / "psyche-krdp-server"
INFO = REMOTE / "psyche-remote-desktop-info"
AUTOSTART = REMOTE / "psyche-krdp.desktop"


def stage_server(base, stubs, extra_env=None):
    """Copy the server next to a stub PATH and a throwaway configuration."""
    script = base / "server"
    script.write_text(SERVER.read_text().replace(
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "PATH=" + str(stubs) + ":/usr/bin:/bin", 1))
    script.chmod(0o755)
    home = base / "home"
    home.mkdir()
    certificate = base / "certificate"
    certificate.mkdir()
    (certificate / "krdp.crt").write_text("test certificate\n")
    (certificate / "krdp.key").write_text("test key\n")
    environment = dict(
        os.environ,
        HOME=str(home),
        XDG_CONFIG_HOME=str(base / "config"),
        XDG_STATE_HOME=str(base / "state"),
        PSYCHE_KRDP_CERT_DIR=str(certificate))
    environment.update(extra_env or {})
    return script, environment


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_for(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class RemoteDesktopContract(unittest.TestCase):
    def test_kde_profile_installs_krdp_without_a_baked_password(self):
        packages = (ROOT / "nura_pmaports/rootfs/desktops/kde/packages.txt").read_text().splitlines()
        self.assertIn("krdp", packages)
        self.assertIn("xdg-desktop-portal-kde", packages)
        self.assertIn("gsettings-desktop-schemas", packages)
        self.assertNotIn("openssl", packages)
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn("remote-desktop/psyche-krdp-server", build)
        self.assertIn("remote-desktop/psyche-remote-desktop-info", build)
        self.assertIn("remote-desktop/psyche-krdp.desktop", build)
        self.assertIn("rdp-compat-shim.c", build)
        self.assertIn("/usr/local/lib/psyche-krdp/rdp-compat.so", build)

    def test_krdp_uses_portal_capture_and_all_network_interfaces(self):
        server = SERVER.read_text()
        self.assertIn("krdpserver --address", server)
        self.assertNotIn("--plasma", server)
        self.assertIn('"$permission_store.SetPermission"', server)
        self.assertIn("kde-authorized true remote-desktop org.kde.krdp-server \"['yes']\"", server)
        self.assertIn("--desktopfile org.kde.krdp-server", server)
        self.assertIn("address=${PSYCHE_KRDP_ADDRESS:-0.0.0.0}", server)
        self.assertIn("--address \"$address\" --port \"$port\"", server)
        self.assertIn("/dev/urandom", server)
        self.assertIn("command -v winpr-hash3", server)
        self.assertIn("winpr-hash3 -u", server)
        self.assertIn("PSYCHE_KRDP_SAM_FILE=$sam_file", server)
        self.assertIn("LD_PRELOAD=$rdp_compat_shim", server)
        self.assertIn('chmod 0600 "$sam_tmp"', server)
        self.assertIn("unset XDG_ACTIVATION_TOKEN", server)
        self.assertIn("KRDP exited with status %d", server)
        self.assertIn("restarting in 3 seconds", server)
        self.assertNotIn("password=", server)
        autostart = AUTOSTART.read_text()
        self.assertIn("Exec=/usr/local/libexec/psyche-krdp-server", autostart)
        self.assertIn("OnlyShowIn=KDE;", autostart)
        self.assertIn("zkde_screencast_unstable_v1", autostart)

    def test_compat_shim_fixes_h264_level_and_enables_nla(self):
        shim = (REMOTE / "rdp-compat-shim.c").read_text()
        self.assertIn("avcodec_find_encoder_by_name", shim)
        self.assertIn("avcodec_open2", shim)
        self.assertIn("LIBX264_LEVEL_5_1 51", shim)
        self.assertIn('"level", LIBX264_LEVEL_5_1', shim)
        self.assertIn("dlsym(RTLD_NEXT", shim)
        self.assertIn("freerdp_settings_set_bool", shim)
        self.assertIn("FREERDP_NLA_SECURITY", shim)
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn("-Os -s -shared", build)
        self.assertIn("-nostdlib", build)
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn("/usr/local/lib/psyche-krdp/rdp-compat.so", audit)

    def test_setup_generates_private_credentials_and_certificate(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            environment = dict(
                os.environ,
                HOME=str(base / "home"),
                XDG_CONFIG_HOME=str(base / "config"),
                XDG_STATE_HOME=str(base / "state"),
                PSYCHE_KRDP_CERT_DIR=str(base / "certificate"),
            )
            (base / "home").mkdir()
            certificate = base / "certificate"
            certificate.mkdir()
            (certificate / "krdp.crt").write_text("test certificate\n")
            (certificate / "krdp.key").write_text("test key\n")
            (certificate / "krdp.fingerprint").write_text("AA:BB:CC\n")
            subprocess.run([str(SERVER), "--setup"], env=environment, check=True)
            config = base / "config" / "psyche-krdp"
            password = config / "password"
            self.assertRegex(password.read_text().strip(), r"^[0-9a-f]{32}$")
            for path in (config / "username", password):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            original_password = password.read_bytes()
            subprocess.run([str(SERVER), "--setup"], env=environment, check=True)
            self.assertEqual(password.read_bytes(), original_password)

            info = subprocess.run([str(INFO)], env=environment, check=True,
                                  text=True, capture_output=True).stdout
            self.assertIn("Windows RDP username: psyche-remote", info)
            self.assertIn("Windows RDP password: ", info)
            self.assertIn("RDP port: 3389", info)
            self.assertIn("TLS certificate SHA-256 fingerprint", info)

    def test_stop_request_terminates_the_server_instead_of_restarting_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stubs = base / "stubs"
            stubs.mkdir()
            (stubs / "winpr-hash3").write_text(
                "#!/bin/sh\nprintf 'user:::sam\n'\n")
            (stubs / "gdbus").write_text("#!/bin/sh\nexit 0\n")
            (stubs / "krdpserver").write_text(
                "#!/bin/sh\n"
                "trap 'printf stopped > \"$PSYCHE_KRDP_TEST_STOP\"; exit 0' TERM\n"
                "printf '%s' \"$$\" > \"$PSYCHE_KRDP_TEST_PID\"\n"
                "while :; do sleep 1; done\n")
            for name in ("winpr-hash3", "gdbus", "krdpserver"):
                (stubs / name).chmod(0o755)
            script = base / "server"
            script.write_text(SERVER.read_text().replace(
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "PATH=" + str(stubs) + ":/usr/bin:/bin", 1))
            script.chmod(0o755)
            home = base / "home"
            home.mkdir()
            certificate = base / "certificate"
            certificate.mkdir()
            (certificate / "krdp.crt").write_text("test certificate\n")
            (certificate / "krdp.key").write_text("test key\n")
            environment = dict(
                os.environ,
                HOME=str(home),
                XDG_CONFIG_HOME=str(base / "config"),
                XDG_STATE_HOME=str(base / "state"),
                PSYCHE_KRDP_CERT_DIR=str(certificate),
                PSYCHE_KRDP_TEST_PID=str(base / "child.pid"),
                PSYCHE_KRDP_TEST_STOP=str(base / "child.stop"),
                PSYCHE_KRDP_TEST_LOG=str(base / "child.log"))
            log = base / "state" / "psyche-krdp" / "server.log"
            process = subprocess.Popen([str(script)], env=environment,
                                       stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            try:
                self.assertTrue(wait_for(lambda: log.exists() and
                                         "starting KRDP" in log.read_text()),
                                "the server never started")
                self.assertTrue(wait_for(lambda: (base / "child.pid").exists()))
                pid = int((base / "child.pid").read_text())
                process.send_signal(signal.SIGTERM)
                self.assertEqual(process.wait(timeout=15), 0)
                self.assertTrue(wait_for(lambda: (base / "child.stop").exists()),
                                "the server did not receive the stop request")
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                self.assertNotIn("restarting in 3 seconds", log.read_text())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=15)

    def test_restart_loop_keeps_the_log_bounded(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stubs = base / "stubs"
            stubs.mkdir()
            (stubs / "winpr-hash3").write_text(
                "#!/bin/sh\nprintf 'user:::sam\n'\n")
            (stubs / "gdbus").write_text("#!/bin/sh\nexit 0\n")
            (stubs / "krdpserver").write_text(
                "#!/bin/sh\n"
                "printf 'iteration\\n' >> \"$PSYCHE_KRDP_TEST_COUNT\"\n"
                "i=0\n"
                "while [ \"$i\" -lt 200 ]; do\n"
                "  printf '%s\\n' '0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000'\n"
                "  i=$((i + 1))\n"
                "done\n"
                "exit 1\n")
            for name in ("winpr-hash3", "gdbus", "krdpserver"):
                (stubs / name).chmod(0o755)
            script = base / "server"
            script.write_text(SERVER.read_text().replace(
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "PATH=" + str(stubs) + ":/usr/bin:/bin", 1))
            script.chmod(0o755)
            home = base / "home"
            home.mkdir()
            certificate = base / "certificate"
            certificate.mkdir()
            (certificate / "krdp.crt").write_text("test certificate\n")
            (certificate / "krdp.key").write_text("test key\n")
            count = base / "iterations"
            environment = dict(
                os.environ,
                HOME=str(home),
                XDG_CONFIG_HOME=str(base / "config"),
                XDG_STATE_HOME=str(base / "state"),
                PSYCHE_KRDP_CERT_DIR=str(certificate),
                PSYCHE_KRDP_LOG_LIMIT="2000",
                PSYCHE_KRDP_TEST_COUNT=str(count))
            log = base / "state" / "psyche-krdp" / "server.log"
            process = subprocess.Popen([str(script)], env=environment,
                                       stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            try:
                self.assertTrue(wait_for(lambda: count.exists() and
                                         len(count.read_text().splitlines()) >= 2),
                                "the server did not restart after a failure")
                # The stub writes the whole iteration after announcing it, so
                # a single sample can land before the output is complete: track
                # the peak instead of racing the child.
                peak = 0
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and peak <= 20000:
                    peak = max(peak, log.stat().st_size)
                    time.sleep(0.02)
                self.assertGreater(peak, 20000)
                process.send_signal(signal.SIGTERM)
                self.assertEqual(process.wait(timeout=15), 0)
                self.assertLess(log.stat().st_size, 24000)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=15)

    def test_offline_assembly_prepares_the_schema_cache_before_preflight_returns(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        compile_step = 'glib-compile-schemas --strict "$schema_dir"'
        self.assertIn('schema_dir="$rootfs/usr/share/glib-2.0/schemas"', build)
        self.assertLess(build.index(compile_step), build.index("if (( preflight )); then"))
        # GNOME and Xfce resolve GSettings through the same cache, so the
        # compile step cannot live inside the SDDM-only branch.
        self.assertLess(build.index(compile_step), build.index('case "$desktop_display_manager" in'))
        self.assertIn('chmod 0644 "$schema_dir/gschemas.compiled"', build)
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn('schema_dir = "/usr/share/glib-2.0/schemas"', audit)
        self.assertIn('schema_cache = f"{schema_dir}/gschemas.compiled"', audit)
        self.assertLess(audit.index('schema_cache = f"{schema_dir}/gschemas.compiled"'),
                        audit.index('if expected_manifest["display_manager"] == "sddm":'))
        # The build compiles the cache only for a profile that ships schema XML,
        # so the read-back must derive the same condition from the image instead
        # of failing a schema-free profile for a file the build never created.
        self.assertIn('read("stat", schema_dir, allow_missing=True)', audit)
        self.assertIn('if any(name.endswith(".gschema.xml") for name in schema_entries):', audit)
        self.assertLess(audit.index('if any(name.endswith(".gschema.xml") for name in schema_entries):'),
                        audit.index('if expected_manifest["display_manager"] == "sddm":'))

    def test_schema_probe_survives_a_bracketed_build_directory(self):
        # The build directory is caller-supplied, so it may contain `[` or `*`.
        # `compgen -G "$schema_dir/*.gschema.xml"` (and a bare glob) reads such a
        # character as pattern syntax and reports no match, which silently
        # skipped the compile; probe the directory with find() instead.
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        # Only the explanatory comment may name the old probe.
        self.assertEqual([line for line in build.splitlines()
                          if "compgen -G" in line and not line.lstrip().startswith("#")], [])
        probes = [line for line in build.splitlines() if line.startswith("schema_xml=$(find ")]
        self.assertEqual(len(probes), 1, "the schema probe moved or was duplicated")
        with tempfile.TemporaryDirectory() as temporary:
            schema_dir = Path(temporary) / "build[1]" / "usr/share/glib-2.0/schemas"
            schema_dir.mkdir(parents=True)
            schema = schema_dir / "org.psyche.test.gschema.xml"
            schema.write_text("<schemas/>")
            legacy = subprocess.run(
                ["bash", "-c", 'compgen -G "$1/*.gschema.xml" >/dev/null', "probe", str(schema_dir)],
                capture_output=True, text=True)
            self.assertNotEqual(legacy.returncode, 0,
                                "the legacy probe unexpectedly matches a bracketed path")
            found = subprocess.run(
                ["bash", "-c", "set -euo pipefail\nschema_dir=$1\n" + probes[0] +
                 '\n[ -n "$schema_xml" ]', "probe", str(schema_dir)],
                capture_output=True, text=True)
            self.assertEqual(found.returncode, 0, found.stderr)
            # No schema XML and a missing directory both skip the compile quietly.
            schema.unlink()
            empty = subprocess.run(
                ["bash", "-c", "set -euo pipefail\nschema_dir=$1\n" + probes[0] +
                 '\n[ -z "$schema_xml" ]', "probe", str(schema_dir)],
                capture_output=True, text=True)
            self.assertEqual(empty.returncode, 0, empty.stderr)
            absent = subprocess.run(
                ["bash", "-c", "set -euo pipefail\nschema_dir=$1\n" + probes[0] +
                 '\n[ -z "$schema_xml" ]', "probe", str(schema_dir / "missing")],
                capture_output=True, text=True)
            self.assertEqual(absent.returncode, 0, absent.stderr)

    def test_unreadable_password_stops_before_the_sam_is_built(self):
        # `winpr-hash3 -p "$(cat password)"` keeps running when the read fails,
        # so a permission problem used to produce a SAM for an empty password.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stubs = base / "stubs"
            stubs.mkdir()
            marker = base / "hashed"
            (stubs / "winpr-hash3").write_text(
                "#!/bin/sh\nprintf 'ran\\n' >> " + str(marker) + "\nprintf 'user:::sam\\n'\n")
            (stubs / "gdbus").write_text("#!/bin/sh\nexit 0\n")
            (stubs / "krdpserver").write_text("#!/bin/sh\nexit 1\n")
            # `cat` fails only for the password; everything else stays real.
            (stubs / "cat").write_text(
                "#!/bin/sh\ncase $1 in\n  */password) exit 1 ;;\nesac\nexec /bin/cat \"$@\"\n")
            for name in ("winpr-hash3", "gdbus", "krdpserver", "cat"):
                (stubs / name).chmod(0o755)
            script, environment = stage_server(base, stubs)
            result = subprocess.run([str(script)], env=environment,
                                    capture_output=True, text=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(marker.exists(), "the SAM was built from an unreadable password")
            self.assertFalse((base / "config" / "psyche-krdp" / "sam").exists())

    def test_restarted_server_keeps_the_password_the_sam_was_built_from(self):
        # The SAM is generated once; re-reading the file on every restart would
        # hand the next server a password that SAM was never generated from.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stubs = base / "stubs"
            stubs.mkdir()
            passwords = base / "passwords"
            (stubs / "winpr-hash3").write_text(
                "#!/bin/sh\nprintf 'user:::sam\\n'\n")
            (stubs / "gdbus").write_text("#!/bin/sh\nexit 0\n")
            (stubs / "krdpserver").write_text(
                "#!/bin/sh\n"
                "while [ $# -gt 0 ]; do\n"
                "  if [ \"$1\" = --password ]; then printf '%s\\n' \"$2\" >> " + str(passwords) + "; fi\n"
                "  shift\n"
                "done\n"
                "exit 1\n")
            for name in ("winpr-hash3", "gdbus", "krdpserver"):
                (stubs / name).chmod(0o755)
            script, environment = stage_server(base, stubs)
            config = base / "config" / "psyche-krdp"
            config.mkdir(parents=True)
            (config / "username").write_text("psyche-remote\n")
            (config / "password").write_text("first-secret\n")
            process = subprocess.Popen([str(script)], env=environment,
                                       stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            try:
                self.assertTrue(wait_for(lambda: passwords.exists() and
                                         len(passwords.read_text().split()) >= 1),
                                "the server never started")
                (config / "password").write_text("second-secret\n")
                self.assertTrue(wait_for(lambda: len(passwords.read_text().split()) >= 2,
                                         timeout=20),
                                "the server did not restart")
            finally:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=15)
            used = passwords.read_text().split()
            self.assertEqual(used[:2], ["first-secret", "first-secret"])

    def test_second_start_leaves_the_running_sam_and_log_alone(self):
        # The lock used to be taken after the SAM was replaced and the log was
        # trimmed, so a duplicate start wiped the active session's log before
        # discovering that it had nothing to do.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stubs = base / "stubs"
            stubs.mkdir()
            hashed = base / "hashed"
            pid_file = base / "child.pid"
            (stubs / "winpr-hash3").write_text(
                "#!/bin/sh\nprintf 'run\\n' >> " + str(hashed) + "\nprintf 'user:::sam\\n'\n")
            (stubs / "gdbus").write_text("#!/bin/sh\nexit 0\n")
            (stubs / "krdpserver").write_text(
                "#!/bin/sh\n"
                "printf '%s' \"$$\" > \"$PSYCHE_KRDP_TEST_PID\"\n"
                "i=0\n"
                "while [ \"$i\" -lt 50 ]; do\n"
                "  printf '%s\\n' 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'\n"
                "  i=$((i + 1))\n"
                "done\n"
                "while :; do sleep 1; done\n")
            for name in ("winpr-hash3", "gdbus", "krdpserver"):
                (stubs / name).chmod(0o755)
            script, environment = stage_server(
                base, stubs, {"PSYCHE_KRDP_LOG_LIMIT": "100",
                              "PSYCHE_KRDP_TEST_PID": str(pid_file)})
            log = base / "state" / "psyche-krdp" / "server.log"
            first = subprocess.Popen([str(script)], env=environment,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
            try:
                self.assertTrue(wait_for(lambda: pid_file.exists() and
                                         log.exists() and log.stat().st_size > 200),
                                "the first instance never produced output")
                pid = pid_file.read_text()
                size = log.stat().st_size
                second = subprocess.run([str(script)], env=environment,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(second.returncode, 0, second.stderr)
                self.assertEqual(log.stat().st_size, size,
                                 "the duplicate start trimmed the running log")
                self.assertEqual(pid_file.read_text(), pid,
                                 "the duplicate start spawned a second server")
                self.assertEqual(len(hashed.read_text().split()), 1,
                                 "the duplicate start rebuilt the SAM")
            finally:
                first.send_signal(signal.SIGTERM)
                try:
                    first.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    first.kill()
                    first.wait(timeout=15)
                if pid_file.exists():
                    try:
                        os.kill(int(pid_file.read_text()), signal.SIGKILL)
                    except (ProcessLookupError, ValueError):
                        pass

    def test_stop_is_bounded_when_the_server_ignores_term(self):
        # krdpserver can ignore TERM; the wrapper must still exit, or the
        # session keeps a desktop sharing process and a held instance lock.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stubs = base / "stubs"
            stubs.mkdir()
            pid_file = base / "child.pid"
            (stubs / "winpr-hash3").write_text(
                "#!/bin/sh\nprintf 'user:::sam\\n'\n")
            (stubs / "gdbus").write_text("#!/bin/sh\nexit 0\n")
            (stubs / "krdpserver").write_text(
                "#!/bin/sh\n"
                "trap '' TERM\n"
                "printf '%s' \"$$\" > \"$PSYCHE_KRDP_TEST_PID\"\n"
                "while :; do sleep 1; done\n")
            for name in ("winpr-hash3", "gdbus", "krdpserver"):
                (stubs / name).chmod(0o755)
            script, environment = stage_server(
                base, stubs, {"PSYCHE_KRDP_STOP_GRACE": "1",
                              "PSYCHE_KRDP_TEST_PID": str(pid_file)})
            process = subprocess.Popen([str(script)], env=environment,
                                       stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            pid = None
            try:
                self.assertTrue(wait_for(lambda: pid_file.exists() and
                                         pid_file.read_text().strip() != ""),
                                "the server never started")
                pid = int(pid_file.read_text())
                process.send_signal(signal.SIGTERM)
                self.assertEqual(process.wait(timeout=15), 0,
                                 "the wrapper blocked on a server that ignores TERM")
                self.assertTrue(wait_for(lambda: not _alive(pid), timeout=10),
                                "the server survived the stop request")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=15)
                if pid is not None and _alive(pid):
                    os.kill(pid, signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
