#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""The boot contract the auditor shares with the initramfs, without an image."""
import sys
import unittest
from pathlib import Path
from unittest import mock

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

    def test_systemd_and_busybox_utilities_can_coexist(self):
        for init in ("/lib/systemd/systemd", "/usr/lib/systemd/systemd"):
            with self.subTest(init=init):
                self.assertIsNone(audit_rootfs_common.handoff_error(0o755, 0o755, init, True))

    def test_resolve_follows_merged_usr_parents_and_absolute_init_links(self):
        for target in ("usr/sbin", "/usr/sbin"):
            links = {"/sbin": target, "/usr/sbin/init": "/lib/systemd/systemd", "/lib": "usr/lib"}
            with self.subTest(target=target), \
                    mock.patch.object(audit_rootfs_common, "link_target",
                                      side_effect=lambda _image, path: links.get(path)), \
                    mock.patch.object(audit_rootfs_common, "read_image", return_value=b"stat") as read:
                self.assertEqual(audit_rootfs_common.resolve("image", "/sbin/init"),
                                 "/usr/lib/systemd/systemd")
                read.assert_called_once_with("image", "stat", "/usr/lib/systemd/systemd", allow_missing=True)

    def test_resolve_rejects_symlink_loops_and_root_escape(self):
        for links in ({"/sbin": "/sbin"}, {"/sbin": "../outside"}):
            with self.subTest(links=links), \
                    mock.patch.object(audit_rootfs_common, "link_target",
                                      side_effect=lambda _image, path: links.get(path)):
                self.assertIsNone(audit_rootfs_common.resolve("image", "/sbin/init"))

    def test_an_init_pointing_at_an_absent_busybox_is_reported(self):
        self.assertEqual(
            audit_rootfs_common.handoff_error(0o755, 0o755, "/bin/busybox", False),
            "rootfs /sbin/init points at a missing /bin/busybox")


if __name__ == "__main__":
    unittest.main()
