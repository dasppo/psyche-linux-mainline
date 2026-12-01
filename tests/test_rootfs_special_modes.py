# SPDX-License-Identifier: GPL-3.0-only
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import restore_rootfs_special_modes as special_modes


class SpecialModeTable(unittest.TestCase):
    def test_launch_helper_is_required_setuid_root_messagebus(self):
        spec = next(s for s in special_modes.SPECIAL_MODES
                    if s.path == "usr/libexec/dbus-daemon-launch-helper")
        self.assertEqual((spec.mode, spec.owner, spec.group, spec.required),
                         (0o4750, "root", "messagebus", True))

    def test_authentication_helpers_keep_their_special_bits(self):
        by_path = {spec.path: spec for spec in special_modes.SPECIAL_MODES}
        self.assertEqual(by_path["usr/bin/pkexec"].mode, 0o4755)
        self.assertEqual(by_path["usr/lib/polkit-1/polkit-agent-helper-1"].mode, 0o4755)
        self.assertEqual((by_path["usr/sbin/unix_chkpwd"].mode,
                          by_path["usr/sbin/unix_chkpwd"].group), (0o2755, "shadow"))
        self.assertEqual(by_path["usr/libexec/Xorg.wrap"].mode, 0o4555)


class SpecialModePlanning(unittest.TestCase):
    def staging_root(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / ".rootfs.test" / "rootfs"
        (root / "etc/apk").mkdir(parents=True)
        (root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
        (root / "etc/group").write_text("root:x:0:\nshadow:x:42:\nmessagebus:x:101:\n")
        for spec in special_modes.SPECIAL_MODES:
            target = root / spec.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"")
            target.chmod(0o755)
        return root

    def test_plan_resolves_target_accounts(self):
        root = self.staging_root()
        planned = special_modes.plan(root)
        helper = next(item for item in planned
                      if item[0].path == "usr/libexec/dbus-daemon-launch-helper")
        self.assertEqual((helper[2], helper[3]), (0, 101))
        chkpwd = next(item for item in planned if item[0].path == "usr/sbin/unix_chkpwd")
        self.assertEqual((chkpwd[2], chkpwd[3]), (0, 42))

    def test_plan_skips_absent_optional_helpers(self):
        root = self.staging_root()
        (root / "usr/libexec/Xorg.wrap").unlink()
        paths = {item[0].path for item in special_modes.plan(root)}
        self.assertNotIn("usr/libexec/Xorg.wrap", paths)

    def test_plan_rejects_missing_required_helper(self):
        root = self.staging_root()
        (root / "usr/libexec/dbus-daemon-launch-helper").unlink()
        with self.assertRaises(ValueError):
            special_modes.plan(root)

    def test_plan_rejects_unknown_group(self):
        root = self.staging_root()
        (root / "etc/group").write_text("root:x:0:\n")
        with self.assertRaises(ValueError):
            special_modes.plan(root)

    def test_plan_never_chmods_through_a_busybox_symlink(self):
        # shadow replaces the busybox applet symlink. Without shadow the symlink
        # must be skipped instead of being chmod'ed towards /bin/busybox.
        root = self.staging_root()
        target = root / "usr/bin/passwd"
        target.unlink()
        target.symlink_to("/bin/busybox")
        paths = {item[0].path for item in special_modes.plan(root)}
        self.assertNotIn("usr/bin/passwd", paths)


class SpecialModeApplication(unittest.TestCase):
    def test_apply_restores_mode_and_owner(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "helper"
            target.write_bytes(b"")
            target.chmod(0o755)
            special_modes.apply(target, 0o4750, os.getuid(), os.getgid())
            current = target.stat()
            self.assertEqual((current.st_uid, current.st_gid, stat.S_IMODE(current.st_mode)),
                             (os.getuid(), os.getgid(), 0o4750))


class BuildIntegration(unittest.TestCase):
    def test_staging_restores_modes_after_the_ownership_pass(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        ownership = build.index('chown -R 0:0 "$ROOTFS"')
        restore = build.index("restore_rootfs_special_modes.py")
        image = build.index("mkfs.ext4 -q -F")
        self.assertLess(ownership, restore)
        self.assertLess(restore, image)
        # The restore must stay inside the fakeroot shell, otherwise the
        # applied ownership is not recorded in the ext4 image.
        self.assertLess(build.index("fakeroot env"), restore)

    def test_machine_info_reports_the_device_tree_chassis(self):
        dts = (ROOT / "kernel/dts/sm8250-xiaomi-psyche.dts").read_text()
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn('chassis-type = "handset";', dts)
        self.assertIn("CHASSIS=handset", build)

    def test_image_audit_reads_back_the_launch_helper_mode(self):
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn("/usr/libexec/dbus-daemon-launch-helper", audit)
        self.assertIn("4750", audit)


if __name__ == "__main__":
    unittest.main()
