# SPDX-License-Identifier: GPL-3.0-only
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import audit_rootfs_common


class ConsoleProfileAudit(unittest.TestCase):
    def test_clean_console_has_no_graphical_service_or_daemon_account(self):
        self.assertEqual(
            audit_rootfs_common.console_profile_errors("console", {},
                                                       "root:x:0:0:root:/root:/bin/sh\n"),
            [])

    def test_console_rejects_a_display_manager_alias_or_unit(self):
        paths = {
            "/etc/systemd/system/display-manager.service": True,
            "/usr/lib/systemd/system/display-manager.service": True,
            "/etc/systemd/system/graphical.target.wants/display-manager.service": True,
            "/usr/lib/systemd/system/sddm.service": True,
            "/etc/systemd/system/gdm3.service": True,
            "/usr/lib/systemd/system/gdm3.service": True,
            "/usr/lib/systemd/system/graphical.target.wants/gdm3.service": True,
        }
        errors = audit_rootfs_common.console_profile_errors("console", paths, "")
        self.assertIn("display-manager path is present: "
                      "/etc/systemd/system/display-manager.service", errors)
        self.assertIn("display-manager path is present: "
                      "/usr/lib/systemd/system/display-manager.service", errors)
        self.assertIn("display-manager path is present: "
                      "/etc/systemd/system/graphical.target.wants/display-manager.service", errors)
        self.assertIn("display-manager path is present: "
                      "/usr/lib/systemd/system/sddm.service", errors)
        self.assertIn("display-manager path is present: "
                      "/etc/systemd/system/gdm3.service", errors)
        self.assertIn("display-manager path is present: "
                      "/usr/lib/systemd/system/gdm3.service", errors)
        self.assertIn("display-manager path is present: "
                      "/usr/lib/systemd/system/graphical.target.wants/gdm3.service", errors)

    def test_console_rejects_known_display_manager_accounts(self):
        passwd = ("root:x:0:0:root:/root:/bin/sh\n"
                  "sddm:x:105:105:SDDM:/var/lib/sddm:/sbin/nologin\n"
                  "gdm:x:32:32:Gnome Display Manager:/var/lib/gdm:/sbin/nologin\n"
                  "gdm3:x:115:121:GDM:/var/lib/gdm3:/sbin/nologin\n"
                  "Debian-gdm:x:114:120:Gnome Display Manager:/var/lib/gdm3:/sbin/nologin\n")
        errors = audit_rootfs_common.console_profile_errors("console", {}, passwd)
        self.assertEqual(errors, ["display-manager daemon accounts are present: "
                                 "Debian-gdm, gdm, gdm3, sddm"])

    def test_graphical_profiles_are_not_subject_to_console_checks(self):
        paths = {"/etc/systemd/system/display-manager.service": True}
        passwd = "sddm:x:105:105:SDDM:/var/lib/sddm:/sbin/nologin\n"
        self.assertEqual(audit_rootfs_common.console_profile_errors("kde", paths, passwd), [])


if __name__ == "__main__":
    unittest.main()
