# SPDX-License-Identifier: GPL-3.0-only
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REMOTE = ROOT / "nura_pmaports/rootfs/desktops/kde/remote-desktop"
SERVER = REMOTE / "psyche-krdp-server"
INFO = REMOTE / "psyche-remote-desktop-info"
AUTOSTART = REMOTE / "psyche-krdp.desktop"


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

    def test_offline_assembly_prepares_the_schema_cache_before_preflight_returns(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        compile_step = 'glib-compile-schemas --strict "$schema_dir"'
        self.assertIn('schema_dir="$rootfs/usr/share/glib-2.0/schemas"', build)
        self.assertLess(build.index(compile_step), build.index("if (( preflight )); then"))
        self.assertIn('chmod 0644 "$schema_dir/gschemas.compiled"', build)
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn("/usr/share/glib-2.0/schemas/gschemas.compiled", audit)


if __name__ == "__main__":
    unittest.main()
