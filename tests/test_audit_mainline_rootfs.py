# SPDX-License-Identifier: GPL-3.0-only
"""Synthetic debugfs stat fixtures and strict rootfs audit failure checks."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import audit_mainline_rootfs as audit


HELPERS = {
    "/usr/libexec/dbus-daemon-launch-helper": ("4750", 0, 101),
    "/usr/bin/pkexec": ("4755", 0, 0),
    "/usr/lib/polkit-1/polkit-agent-helper-1": ("4755", 0, 0),
    "/usr/sbin/unix_chkpwd": ("2755", 0, 42),
}
LAUNCH_HELPER = "/usr/libexec/dbus-daemon-launch-helper"


def inode_stat(mode, uid=0, gid=0, kind="regular"):
    # Layout from debugfs stat; inode number, size and timestamps are synthetic.
    return (f"Inode: 12   Type: {kind}    Mode:  {mode}   Flags: 0x80000\n"
            f"Generation: 0    Version: 0x00000000:00000000\n"
            f"User: {uid:5d}   Group: {gid:5d}   Project:     0   Size: 17\n"
            "File ACL: 0\nLinks: 1   Blockcount: 2\n").encode()


class SpecialModeAudit(unittest.TestCase):
    def fixtures(self, prefix="0"):
        return {path: inode_stat(prefix + mode, uid, gid)
                for path, (mode, uid, gid) in HELPERS.items()}

    def run_audit(self, fixtures):
        def read(operation, path):
            self.assertEqual(operation, "stat")
            return fixtures[path]
        audit.audit_special_modes(read)

    def test_debugfs_147_leading_zero_modes(self):
        self.run_audit(self.fixtures())

    def test_older_unprefixed_special_modes(self):
        self.run_audit(self.fixtures(prefix=""))

    def test_each_helper_rejects_missing_or_wrong_special_bits(self):
        for path, (expected, uid, gid) in HELPERS.items():
            wrong_special = "2" if expected.startswith("4") else "4"
            for mode in ("0" + expected[1:], wrong_special + expected[1:],
                         "6" + expected[1:], expected[:-1] + "7"):
                for prefix in ("", "0"):
                    with self.subTest(path=path, mode=prefix + mode):
                        fixtures = self.fixtures()
                        fixtures[path] = inode_stat(prefix + mode, uid, gid)
                        with self.assertRaises(ValueError):
                            self.run_audit(fixtures)

    def test_each_helper_rejects_wrong_inode_type(self):
        for path, (mode, uid, gid) in HELPERS.items():
            for kind in ("directory", "symlink", "character special"):
                with self.subTest(path=path, kind=kind):
                    fixtures = self.fixtures()
                    fixtures[path] = inode_stat("0" + mode, uid, gid, kind)
                    with self.assertRaises(ValueError):
                        self.run_audit(fixtures)

    def test_launch_helper_rejects_wrong_uid_or_gid(self):
        for uid, gid in ((1, 101), (0, 0), (0, 1010)):
            with self.subTest(uid=uid, gid=gid):
                fixtures = self.fixtures()
                fixtures[LAUNCH_HELPER] = inode_stat("04750", uid, gid)
                with self.assertRaisesRegex(ValueError, "root:messagebus"):
                    self.run_audit(fixtures)

    def test_each_helper_rejects_malformed_mode_fields(self):
        for path, (mode, uid, gid) in HELPERS.items():
            for malformed in ("00" + mode, "1" + mode, mode + "0", mode + "x",
                              mode + "-invalid", "0o" + mode, ""):
                with self.subTest(path=path, mode=malformed):
                    fixtures = self.fixtures()
                    fixtures[path] = inode_stat(malformed, uid, gid)
                    with self.assertRaises(ValueError):
                        self.run_audit(fixtures)

    def test_each_helper_rejects_empty_or_missing_stat_fields(self):
        for path in HELPERS:
            for output in (b"", b"Mode: 04750\n", b"User: 0   Group: 101\n"):
                with self.subTest(path=path, output=output):
                    fixtures = self.fixtures()
                    fixtures[path] = output
                    with self.assertRaises(ValueError):
                        self.run_audit(fixtures)

    def test_symlink_target_cannot_supply_type_mode_or_ownership(self):
        for path, (mode, uid, gid) in HELPERS.items():
            for target in (f"Type: regular Mode: 0{mode} ",
                           f"User: 0 Group: 101 Type: regular Mode: 0{mode} ",
                           inode_stat("0" + mode, uid, gid).decode()):
                with self.subTest(path=path, target=target):
                    fixtures = self.fixtures()
                    fixtures[path] = (inode_stat("0777", uid, gid, "symlink") +
                                      f'Fast link dest: "{target}"\n'.encode())
                    with self.assertRaises(ValueError):
                        self.run_audit(fixtures)

    def test_launch_helper_cannot_take_ownership_from_link_text(self):
        fixtures = self.fixtures()
        fixtures[LAUNCH_HELPER] = (inode_stat("04750", 1, 1) +
                                  b'Fast link dest: "User: 0 Group: 101 "\n')
        with self.assertRaises(ValueError):
            self.run_audit(fixtures)

    def test_rejects_duplicate_or_malformed_inode_headers(self):
        for path, (mode, uid, gid) in HELPERS.items():
            output = inode_stat("0" + mode, uid, gid)
            header = output.splitlines(keepends=True)[0]
            for malformed in (header + output, output + header,
                              b"prefix " + output,
                              output.replace(b"Inode: 12", b"Inode: invalid", 1),
                              output.replace(b"Flags: 0x80000", b"Flags: invalid", 1),
                              output.replace(b" Type:", b"\nType:", 1)):
                with self.subTest(path=path, output=malformed):
                    fixtures = self.fixtures()
                    fixtures[path] = malformed
                    with self.assertRaises(ValueError):
                        self.run_audit(fixtures)

    def test_rejects_ambiguous_or_malformed_ownership_lines(self):
        output = self.fixtures()[LAUNCH_HELPER]
        owner = output.splitlines(keepends=True)[2]
        for malformed in (output + owner,
                          output + b"User: 1 Group: 1 Size: 17\n",
                          output.replace(owner, b"prefix " + owner),
                          output.replace(b"Group:   101", b"Group: 101x"),
                          output.replace(b"Group:   101", b"Group: 101\n")):
            with self.subTest(output=malformed):
                fixtures = self.fixtures()
                fixtures[LAUNCH_HELPER] = malformed
                with self.assertRaises(ValueError):
                    self.run_audit(fixtures)

    def test_older_owner_line_without_project_field(self):
        fixtures = {path: output.replace(b"   Project:     0", b"")
                    for path, output in self.fixtures(prefix="").items()}
        self.run_audit(fixtures)

    def test_read_errors_propagate_for_each_helper(self):
        for path in HELPERS:
            for error in (OSError("read failed"), ValueError("lookup failed"),
                          subprocess.CalledProcessError(1, ["debugfs"])):
                with self.subTest(path=path, error=type(error).__name__):
                    fixtures = self.fixtures()
                    def read(operation, requested):
                        self.assertEqual(operation, "stat")
                        if requested == path:
                            raise error
                        return fixtures[requested]
                    with self.assertRaises(type(error)) as caught:
                        audit.audit_special_modes(read)
                    self.assertIs(caught.exception, error)


class DebugfsReadFailures(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        (self.bundle / "kernel.release").write_text("synthetic-release\n")

    def test_zero_exit_lookup_or_read_diagnostic_remains_fatal(self):
        # debugfs exits zero when a lookup fails, so the stderr diagnostic is the
        # only signal and it must abort the audit. The boot-handoff check reads
        # the image first, which is why the failing read is that one and the
        # message names it; tests/test_audit_handoff.py holds the verdict itself.
        for diagnostic in (b"/lib/modules: File not found by ext2_lookup\n",
                           b"ls: short read while reading directory\n"):
            result = subprocess.CompletedProcess(
                ["debugfs"], 0, b"", b"debugfs 1.47.0 (5-Feb-2023)\n" + diagnostic)
            with self.subTest(diagnostic=diagnostic), patch.object(
                    audit.subprocess, "run", return_value=result):
                # "File not found by ext2_lookup" is the one diagnostic a read
                # may tolerate, so the first failing read reports a missing
                # path; any other diagnostic must name the debugfs operation.
                with self.assertRaisesRegex(ValueError, "debugfs .* failed|rootfs "):
                    audit.audit(self.root / "unused.ext4", self.bundle, self.root)

    def test_failed_debugfs_process_remains_fatal(self):
        error = subprocess.CalledProcessError(1, ["debugfs"])
        with patch.object(audit.subprocess, "run", side_effect=error):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                audit.audit(self.root / "unused.ext4", self.bundle, self.root)
            self.assertIs(caught.exception, error)


@unittest.skipUnless(shutil.which("debugfs") and shutil.which("mkfs.ext4"),
                     "debugfs and mkfs.ext4 are required for synthetic image readback")
class SyntheticExt4Audit(unittest.TestCase):
    def test_installed_debugfs_special_modes_and_rejections(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image = root / "synthetic.ext4"
            with image.open("wb") as stream:
                stream.truncate(16 * 1024 * 1024)
            subprocess.run(["mkfs.ext4", "-q", "-F", str(image)],
                           check=True, capture_output=True)
            source = root / "helper"
            source.write_bytes(b"synthetic helper\n")

            def debugfs(command, write=False):
                args = ["debugfs"] + (["-w"] if write else [])
                result = subprocess.run(args + ["-R", command, str(image)],
                                        check=True, capture_output=True)
                self.assertEqual(result.stderr.splitlines()[1:], [])
                return result.stdout

            for directory in ("/usr", "/usr/bin", "/usr/libexec", "/usr/lib",
                              "/usr/lib/polkit-1", "/usr/sbin"):
                debugfs(f"mkdir {directory}", write=True)
            for path, (mode, uid, gid) in HELPERS.items():
                debugfs(f"write {source} {path}", write=True)
                for field, value in (("uid", uid), ("gid", gid),
                                     ("mode", "010" + mode)):
                    debugfs(f"set_inode_field {path} {field} {value}", write=True)

            def read(operation, path):
                self.assertEqual(operation, "stat")
                return debugfs(f"{operation} {path}")

            audit.audit_special_modes(read)
            for field, wrong, restored in (("mode", "0100750", "0104750"),
                                           ("uid", "1", "0"),
                                           ("gid", "0", "101"),
                                           ("mode", "0044750", "0104750")):
                with self.subTest(field=field, wrong=wrong):
                    debugfs(f"set_inode_field {LAUNCH_HELPER} {field} {wrong}", write=True)
                    with self.assertRaises(ValueError):
                        audit.audit_special_modes(read)
                    debugfs(f"set_inode_field {LAUNCH_HELPER} {field} {restored}", write=True)

            for mode in ("04750", "04755", "02755"):
                target = f"Type: regular Mode: {mode} "
                debugfs(f'symlink /spoof "{target}"', write=True)
                debugfs("set_inode_field /spoof gid 101", write=True)
                spoof = debugfs("stat /spoof")
                self.assertIn(b"Type: symlink", spoof.splitlines()[0])
                self.assertIn(f'Fast link dest: "{target}"'.encode(), spoof)
                for path, (expected, uid, gid) in HELPERS.items():
                    if mode != "0" + expected:
                        continue
                    with self.subTest(path=path, symlink_target=target):
                        def spoof_read(operation, requested):
                            if requested == path:
                                return spoof
                            return read(operation, requested)
                        with self.assertRaises(ValueError):
                            audit.audit_special_modes(spoof_read)
                debugfs("unlink /spoof", write=True)


if __name__ == "__main__":
    unittest.main()
