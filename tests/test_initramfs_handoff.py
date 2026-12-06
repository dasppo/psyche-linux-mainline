# SPDX-License-Identifier: GPL-3.0-only
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


INIT = Path(__file__).resolve().parents[1] / "kernel/initramfs/init"
HANDOFF = INIT.read_text().split("# Execute the rootfs BusyBox", 1)[1]
HANDOFF = "# Execute the rootfs BusyBox" + HANDOFF
# BusyBox can prefer built-in applets over PATH. Always use the test executable.
SWITCH_ROOT = "exec switch_root /newroot /sbin/init"
if HANDOFF.count(SWITCH_ROOT) != 1:
    raise RuntimeError("Expected exactly one root handoff command")
HANDOFF = HANDOFF.replace(SWITCH_ROOT, 'exec "$SWITCH_ROOT" /newroot /sbin/init')
PROBE = "chroot /newroot /bin/busybox test /sbin/init -ef /bin/busybox"
PREPARE = "mkdir -p /newroot/mnt/userdata /newroot/dev /newroot/proc /newroot/sys"
MOVE_USERDATA = "mount --move /mnt/userdata /newroot/mnt/userdata"
MOVE_DEV = "mount --move /dev /newroot/dev"
SHELLS = [("/bin/sh",)]
if shutil.which("bash"):
    SHELLS.append((shutil.which("bash"),))
if shutil.which("busybox"):
    SHELLS.append((shutil.which("busybox"), "ash"))
HARNESS = r"""
log_step() {
    printf '%s\n' "$*" >> "$HANDOFF_LOG"
    [ "$*" != "$FAIL_STEP" ]
}
chroot() {
    log_step chroot "$@" || return 1
    case $* in
        *psyche-kernel-build-id*) [ -n "$CHROOT_BUILD_ID" ] && printf '%s\n' "$CHROOT_BUILD_ID" ;;
    esac
    return "$PROBE_STATUS"
}
setup_usb_rndis() { log_step setup_usb_rndis; }
mkdir() { log_step mkdir "$@"; }
mount() { log_step mount "$@"; }
umount() { log_step umount "$@"; }
rescue_shell() {
    printf 'rescue %s\n' "$*" >> "$HANDOFF_LOG"
    exit 71
}
ROOTFS_IMG=/mnt/userdata/example.img
"""


class InitramfsHandoff(unittest.TestCase):
    def handoff(self, shell, fail_step="", probe_status=0, executor_status=0,
                missing_executor=False, chroot_build_id=""):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            switch_root = root / "switch_root"
            if not missing_executor:
                switch_root.write_text(
                    '#!/bin/sh\nprintf "switch_root %s\\n" "$*" >> "$HANDOFF_LOG"\n'
                    'exit "$EXECUTOR_STATUS"\n'
                )
                switch_root.chmod(0o755)
            log = root / "steps"
            result = subprocess.run(
                [*shell, "-c", HARNESS + HANDOFF], cwd=root,
                env={**os.environ, "PATH": str(root), "HANDOFF_LOG": str(log),
                     "SWITCH_ROOT": str(switch_root), "FAIL_STEP": fail_step,
                     "PROBE_STATUS": str(probe_status), "EXECUTOR_STATUS": str(executor_status),
                     "CHROOT_BUILD_ID": chroot_build_id},
                capture_output=True, text=True, timeout=5,
            )
            return result, log.read_text().splitlines()

    def assert_rescue(self, shell, failure="", probe_status=0):
        result, steps = self.handoff(shell, failure, probe_status)
        self.assertEqual(result.returncode, 71, result.stderr)
        self.assertTrue(steps[-1].startswith("rescue "), steps)
        self.assertFalse(any(step.startswith("switch_root ") for step in steps), steps)
        self.assertFalse(any(step.startswith("umount ") for step in steps), steps)
        return steps

    def test_init_is_not_resolved_through_the_old_root(self):
        # Absolute init symlinks must be resolved by the new root's BusyBox.
        self.assertNotRegex(INIT.read_text(), r"-x\s+['\"]?/newroot/sbin/init")

    def test_success_probes_before_moves_and_teardown(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(steps[0], PROBE)
                self.assertEqual(steps[-1], "switch_root /newroot /sbin/init")
                self.assertLess(steps.index(PROBE), steps.index(PREPARE))
                self.assertLess(steps.index(MOVE_USERDATA), steps.index(MOVE_DEV))
                for teardown in ("umount /sys/fs/pstore", "umount /sys/kernel/config",
                                 "umount /sys", "umount /proc"):
                    self.assertLess(steps.index(MOVE_DEV), steps.index(teardown))
                self.assertIn("umount /newroot/dev/pts", steps)
                self.assertNotIn("umount /dev", steps)

    def test_init_mismatch_or_loader_failure_preserves_all_rescue_mounts(self):
        for shell in SHELLS:
            for status in (1, 126, 127):
                with self.subTest(shell=shell, status=status):
                    steps = self.assert_rescue(shell, probe_status=status)
                    self.assertEqual(steps[0], PROBE)
                    self.assertEqual(len(steps), 2, steps)
                    self.assertNotIn("setup_usb_rndis", steps)
                    self.assertNotIn(PREPARE, steps)
                    self.assertNotIn(MOVE_USERDATA, steps)
                    self.assertNotIn(MOVE_DEV, steps)

    def test_rootfs_metadata_is_read_through_the_new_root(self):
        # A rootfs with lib -> /usr/lib can only be inspected through chroot;
        # testing /newroot/lib from the initramfs resolves against the wrong root.
        source = INIT.read_text()
        self.assertIn('chroot /newroot /bin/busybox test -d "/lib/modules/$release"', source)
        self.assertIn('chroot /newroot /bin/busybox cat /etc/psyche-kernel-build-id', source)
        self.assertNotRegex(source, r"-d\s+[\"']?/newroot/")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell)
                self.assertEqual(result.returncode, 0, result.stderr)
                release = 'chroot /newroot /bin/busybox test -d /lib/modules/'
                self.assertLess(steps.index(PROBE), steps.index(release))
                self.assertLess(steps.index(release), steps.index("setup_usb_rndis"))

    def test_missing_kernel_modules_in_the_new_root_enters_rescue(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell, 'chroot /newroot /bin/busybox test -d /lib/modules/')
                self.assertEqual(result.returncode, 71, result.stderr)
                self.assertEqual(steps[-1], "rescue rootfs kernel release or bundle ID does not match")
                self.assertIn("umount /newroot", steps)
                self.assertIn("umount /mnt/userdata", steps)
                self.assertNotIn(MOVE_USERDATA, steps)
                self.assertNotIn(MOVE_DEV, steps)

    def test_bundle_id_mismatch_enters_rescue(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell, chroot_build_id="deadbeef")
                self.assertEqual(result.returncode, 71, result.stderr)
                self.assertEqual(steps[-1], "rescue rootfs kernel release or bundle ID does not match")
                self.assertNotIn(MOVE_USERDATA, steps)

    def test_mountpoint_failure_enters_rescue(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                steps = self.assert_rescue(shell, PREPARE)
                self.assertNotIn(MOVE_USERDATA, steps)
                self.assertNotIn(MOVE_DEV, steps)

    def test_userdata_move_failure_enters_rescue(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                steps = self.assert_rescue(shell, MOVE_USERDATA)
                self.assertNotIn(MOVE_DEV, steps)

    def test_dev_move_failure_preserves_rescue_mounts(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assert_rescue(shell, MOVE_DEV)

    def test_optional_usb_setup_failure_still_hands_off(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell, "setup_usb_rndis")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(steps[-1], "switch_root /newroot /sbin/init")

    def test_executor_failure_cannot_return_to_rescue_after_exec(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell, executor_status=42)
                self.assertEqual(result.returncode, 42, result.stderr)
                self.assertEqual(steps[-1], "switch_root /newroot /sbin/init")
                self.assertFalse(any(step.startswith("rescue ") for step in steps), steps)

    def test_missing_executor_cannot_return_to_rescue_after_exec(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell, missing_executor=True)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertFalse(any(step.startswith("rescue ") for step in steps), steps)


if __name__ == "__main__":
    unittest.main()
