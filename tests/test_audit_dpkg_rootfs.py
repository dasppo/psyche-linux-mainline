#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Parsing rules of the Debian-family auditor, without an image to read."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import audit_dpkg_rootfs  # noqa: E402


STATUS = """\
Package: base-files
Status: install ok installed
Version: 13ubuntu10
Architecture: arm64
Description: Debian base system miscellaneous files

Package: systemd
Status: install ok unpacked
Version: 255.4-1ubuntu8
Architecture: arm64
Description: system and service manager
 Multi-line description.

Package: dbus
Status: deinstall ok config-files
Version: 1.14.10
Architecture: arm64
"""


class StatusTest(unittest.TestCase):
    def test_every_stanza_is_reported_with_its_state(self):
        records = audit_dpkg_rootfs.parse_status(STATUS)
        self.assertEqual([name for name, _ in records],
                         ["base-files", "systemd", "dbus"])
        self.assertEqual(records[1][1], "install ok unpacked")

    def test_multi_line_description_does_not_start_a_stanza(self):
        records = audit_dpkg_rootfs.parse_status(STATUS)
        self.assertEqual(len(records), 3)

    def test_empty_database_reports_nothing(self):
        self.assertEqual(audit_dpkg_rootfs.parse_status(""), [])

    def test_state_is_taken_from_the_last_word(self):
        # The auditor decides "needs first-boot configuration" from the last
        # word, so a half-configured package must not read as installed.
        records = dict(audit_dpkg_rootfs.parse_status(
            "Package: x\nStatus: install ok half-configured\n"))
        self.assertEqual(records["x"].split()[-1], "half-configured")


if __name__ == "__main__":
    unittest.main()
