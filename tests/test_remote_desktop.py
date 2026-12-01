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
        self.assertIn("flatpak", packages)
        self.assertNotIn("openssl", packages)
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn("remote-desktop/psyche-krdp-server", build)
        self.assertIn("remote-desktop/psyche-remote-desktop-info", build)
        self.assertIn("remote-desktop/psyche-krdp.desktop", build)

    def test_krdp_uses_portal_capture_and_all_network_interfaces(self):
        server = SERVER.read_text()
        self.assertIn("krdpserver --address", server)
        self.assertNotIn("--plasma", server)
        self.assertIn("flatpak permission-set kde-authorized remote-desktop org.kde.krdpserver yes", server)
        self.assertIn("address=${PSYCHE_KRDP_ADDRESS:-0.0.0.0}", server)
        self.assertIn("--address \"$address\" --port \"$port\"", server)
        self.assertIn("/dev/urandom", server)
        self.assertIn("unset XDG_ACTIVATION_TOKEN", server)
        self.assertIn("KRDP exited with status %d", server)
        self.assertIn("restarting in 3 seconds", server)
        self.assertNotIn("password=", server)
        autostart = AUTOSTART.read_text()
        self.assertIn("Exec=/usr/local/libexec/psyche-krdp-server", autostart)
        self.assertIn("OnlyShowIn=KDE;", autostart)
        self.assertIn("zkde_screencast_unstable_v1", autostart)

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

            info = subprocess.run([str(INFO)], env=environment, check=True,
                                  text=True, capture_output=True).stdout
            self.assertIn("Windows RDP username: psyche-remote", info)
            self.assertIn("Windows RDP password: ", info)
            self.assertIn("RDP port: 3389", info)
            self.assertIn("TLS certificate SHA-256 fingerprint", info)


if __name__ == "__main__":
    unittest.main()
