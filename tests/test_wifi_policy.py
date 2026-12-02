# SPDX-License-Identifier: GPL-3.0-only
import configparser
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class WifiPolicy(unittest.TestCase):
    def test_activation_uses_a_valid_ssid_stable_address(self):
        policy = configparser.ConfigParser()
        policy.read(ROOT / "nura_pmaports/rootfs/network/20-wifi-mac.conf")
        self.assertEqual(policy.get("connection", "wifi.cloned-mac-address"), "stable-ssid")
        # Let NetworkManager derive the address from its persistent secret;
        # neither a fixed address nor connection credentials belong here.
        self.assertEqual(set(policy.sections()), {"connection"})
        self.assertEqual(set(policy["connection"]), {"wifi.cloned-mac-address"})

    def test_policy_is_installed_for_every_desktop_and_read_back(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        install = ('install -D -m 0644 "$overlays/network/20-wifi-mac.conf" \\\n'
                   '    "$ROOTFS/etc/NetworkManager/conf.d/20-wifi-mac.conf"')
        self.assertIn(install, build)
        # The policy belongs to shared network setup, after desktop selection.
        self.assertGreater(build.index(install), build.index("    lightdm)\n"))
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn('read("cat", "/etc/NetworkManager/conf.d/20-wifi-mac.conf")', audit)
        self.assertIn('"nura_pmaports/rootfs/network/20-wifi-mac.conf").read_bytes()', audit)


if __name__ == "__main__":
    unittest.main()
