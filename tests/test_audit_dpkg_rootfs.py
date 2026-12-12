#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Parsing rules of the Debian-family auditor, without an image to read."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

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


class AuditCredentialTests(unittest.TestCase):
    def test_cli_uses_inherited_password_hash(self):
        with mock.patch.dict(os.environ, {"PSYCHE_ROOT_PASSWORD_HASH": "synthetic-hash"}, clear=True), \
                mock.patch.object(audit_dpkg_rootfs, "audit") as audit:
            result = audit_dpkg_rootfs.main(["synthetic.img", "synthetic-bundle", "--distro", "ubuntu"])
        self.assertEqual(result, 0)
        audit.assert_called_once_with(Path("synthetic.img"), Path("synthetic-bundle"),
                                      "ubuntu", False, "synthetic-hash", None)

    def test_cli_without_hash_keeps_locked_account_default(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(audit_dpkg_rootfs, "audit") as audit:
            result = audit_dpkg_rootfs.main(["synthetic.img", "synthetic-bundle", "--distro", "debian"])
        self.assertEqual(result, 0)
        self.assertEqual(audit.call_args.args[4], "")

    def test_explicit_empty_hash_overrides_inherited_value(self):
        with mock.patch.dict(os.environ, {"PSYCHE_ROOT_PASSWORD_HASH": "synthetic-hash"}, clear=True), \
                mock.patch.object(audit_dpkg_rootfs, "audit") as audit:
            result = audit_dpkg_rootfs.main(["synthetic.img", "synthetic-bundle", "--distro", "ubuntu",
                                            "--root-password-hash", ""])
        self.assertEqual(result, 0)
        self.assertEqual(audit.call_args.args[4], "")


class AuditProfileTests(unittest.TestCase):
    def audit(self, desktop):
        return audit_dpkg_rootfs.audit(Path("synthetic.img"), Path("synthetic-bundle"),
                                       "debian", False, "", desktop)

    @mock.patch.object(audit_dpkg_rootfs, "audit_board", return_value={"release": "test", "modules": 1})
    @mock.patch.object(audit_dpkg_rootfs, "read_image", return_value=STATUS.encode())
    def test_kde_invokes_desktop_audit_and_cannot_use_firstboot_as_a_fallback(self, _read, _board):
        with mock.patch.object(audit_dpkg_rootfs, "ImageTree") as tree, \
                mock.patch.object(audit_dpkg_rootfs, "audit_desktop", side_effect=ValueError(
                    "Debian KDE needs a fully configured arm64 base")) as desktop, \
                mock.patch.object(audit_dpkg_rootfs, "require_enabled") as enabled:
            with self.assertRaisesRegex(ValueError, "fully configured"):
                self.audit("kde")
            desktop.assert_called_once()
            self.assertIs(desktop.call_args.args[0], tree.return_value.read)
            enabled.assert_not_called()

    @mock.patch.object(audit_dpkg_rootfs, "audit_board", return_value={"release": "test", "modules": 1})
    def test_removed_console_records_need_no_firstboot_configuration(self, _board):
        status = STATUS.replace("install ok unpacked", "install ok installed")
        with mock.patch.object(audit_dpkg_rootfs, "read_image", return_value=status.encode()), \
                mock.patch.object(audit_dpkg_rootfs, "require_enabled") as enabled, \
                mock.patch.object(audit_dpkg_rootfs, "audit_desktop") as desktop, \
                mock.patch("builtins.print"):
            self.audit("console")
            enabled.assert_not_called()
            desktop.assert_not_called()

    @mock.patch.object(audit_dpkg_rootfs, "audit_board", return_value={"release": "test", "modules": 1})
    def test_unpacked_console_records_keep_the_explicit_firstboot_contract(self, _board):
        unit = (audit_dpkg_rootfs.ROOT / "services/systemd/etc/systemd/system" /
                audit_dpkg_rootfs.FIRST_BOOT).read_bytes()
        with mock.patch.object(audit_dpkg_rootfs, "read_image", side_effect=[STATUS.encode(), unit]), \
                mock.patch.object(audit_dpkg_rootfs, "require_enabled") as enabled, \
                mock.patch("builtins.print"):
            self.audit("console")
            enabled.assert_called_once_with(Path("synthetic.img"), audit_dpkg_rootfs.FIRST_BOOT)

    def test_unimplemented_ubuntu_kde_fails_before_the_board_audit(self):
        with mock.patch.object(audit_dpkg_rootfs, "audit_board") as board:
            with self.assertRaisesRegex(ValueError, "unavailable"):
                audit_dpkg_rootfs.audit(Path("synthetic.img"), Path("synthetic-bundle"),
                                       "ubuntu", False, "", "kde")
            board.assert_not_called()

    def test_image_callbacks_resolve_parent_and_library_symlinks_inside_the_image(self):
        for parent_target in ("usr/lib", "/usr/lib"):
            with self.subTest(parent_target=parent_target):
                links = {"/lib": parent_target, "/usr/lib/runtime/lib.so": "lib.so.1"}
                with mock.patch.object(audit_dpkg_rootfs, "link_target",
                                       side_effect=lambda _image, path: links.get(path)), \
                        mock.patch.object(audit_dpkg_rootfs, "read_image", return_value=b"runtime") as read, \
                        mock.patch.object(audit_dpkg_rootfs, "stat_mode", return_value=(0o644, 0, 0)) as stat:
                    tree = audit_dpkg_rootfs.ImageTree(Path("synthetic.img"))
                    self.assertEqual(tree.read("/lib/runtime/lib.so"), b"runtime")
                    read.assert_called_once_with(Path("synthetic.img"), "cat",
                                                 "/usr/lib/runtime/lib.so.1", allow_missing=True)
                    self.assertEqual(tree.stat("/lib/runtime/lib.so"), (0o644, 0, 0))
                    stat.assert_called_once_with(Path("synthetic.img"),
                                                 "/usr/lib/runtime/lib.so.1", allow_missing=True)
                    self.assertEqual(tree.link("/lib/runtime/lib.so"), "lib.so.1")


if __name__ == "__main__":
    unittest.main()
