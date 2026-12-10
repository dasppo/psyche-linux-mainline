#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""The boot contract the auditor shares with the initramfs, without an image."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import audit_rootfs_common  # noqa: E402


class HandoffTest(unittest.TestCase):
    def test_a_busybox_rootfs_boots_its_own_binary(self):
        self.assertIsNone(audit_rootfs_common.handoff_error(0o755, 0o755, "/bin/busybox", True))

    def test_a_systemd_rootfs_boots_its_init(self):
        for init in ("/lib/systemd/systemd", "/usr/lib/systemd/systemd"):
            with self.subTest(init=init):
                self.assertIsNone(audit_rootfs_common.handoff_error(0o755, 0o755, init, False))

    def test_a_missing_or_static_shell_is_reported(self):
        # The initramfs proves it can execute the image by running /bin/sh, so a
        # rootfs without an executable shell never reaches switch_root.
        for mode in (None, 0o644):
            with self.subTest(mode=mode):
                self.assertEqual(
                    audit_rootfs_common.handoff_error(mode, 0o755, "/bin/busybox", True),
                    "rootfs /bin/sh is missing or not executable")

    def test_an_unresolvable_init_is_reported(self):
        self.assertEqual(
            audit_rootfs_common.handoff_error(0o755, 0, None, False),
            "rootfs /sbin/init does not resolve to a file")

    def test_a_non_executable_init_is_reported(self):
        self.assertEqual(
            audit_rootfs_common.handoff_error(0o755, 0o644, "/lib/systemd/systemd", False),
            "rootfs init is not executable: /lib/systemd/systemd")

    def test_busybox_must_be_the_init_when_it_is_present(self):
        # The initramfs runs the equality test on any image with /bin/busybox, so
        # an image that ships both would enter the rescue shell.
        error = audit_rootfs_common.handoff_error(0o755, 0o755, "/lib/systemd/systemd", True)
        self.assertIn("/bin/busybox", error)

    def test_an_init_pointing_at_an_absent_busybox_is_reported(self):
        self.assertEqual(
            audit_rootfs_common.handoff_error(0o755, 0o755, "/bin/busybox", False),
            "rootfs /sbin/init points at a missing /bin/busybox")


if __name__ == "__main__":
    unittest.main()
