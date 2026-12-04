# SPDX-License-Identifier: GPL-3.0-only
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


INIT = Path(__file__).resolve().parents[1] / "kernel/initramfs/init"
HANDOFF = INIT.read_text().split("# Pre-create USB RNDIS gadget", 1)[1]
HANDOFF = "# Pre-create USB RNDIS gadget" + HANDOFF
# BusyBox can prefer built-in applets over PATH. Always use the test executable.
SWITCH_ROOT = "exec switch_root /newroot /sbin/init"
if HANDOFF.count(SWITCH_ROOT) != 1:
    raise RuntimeError("Expected exactly one root handoff command")
HANDOFF = HANDOFF.replace(SWITCH_ROOT, 'exec "$SWITCH_ROOT" /newroot /sbin/init')
PREPARE = "mkdir -p /newroot/mnt/userdata /newroot/dev /newroot/proc /newroot/sys"
MOVE_USERDATA = "mount --move /mnt/userdata /newroot/mnt/userdata"
MOVE_DEV = "mount --move /dev /newroot/dev"
HARNESS = r"""
log_step() {
    printf '%s\n' "$*" >> "$HANDOFF_LOG"
    [ "$*" != "$FAIL_STEP" ]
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
    def handoff(self, fail_step=""):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            switch_root = root / "switch_root"
            switch_root.write_text(
                '#!/bin/sh\nprintf "switch_root %s\\n" "$*" >> "$HANDOFF_LOG"\n'
            )
            switch_root.chmod(0o755)
            log = root / "steps"
            result = subprocess.run(
                ["/bin/sh", "-c", HARNESS + HANDOFF],
                cwd=root,
                env={**os.environ, "PATH": str(root), "HANDOFF_LOG": str(log),
                     "SWITCH_ROOT": str(switch_root), "FAIL_STEP": fail_step},
                capture_output=True, text=True, timeout=5,
            )
            return result, log.read_text().splitlines()

    def assert_rescue(self, failure):
        result, steps = self.handoff(failure)
        self.assertEqual(result.returncode, 71, result.stderr)
        self.assertTrue(steps[-1].startswith("rescue "), steps)
        self.assertFalse(any(step.startswith("switch_root ") for step in steps), steps)
        self.assertFalse(any(step.startswith("umount ") for step in steps), steps)
        return steps

    def test_success_moves_required_mounts_before_teardown(self):
        result, steps = self.handoff()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(steps[-1], "switch_root /newroot /sbin/init")
        self.assertLess(steps.index(MOVE_USERDATA), steps.index(MOVE_DEV))
        for teardown in ("umount /sys/fs/pstore", "umount /sys/kernel/config",
                         "umount /sys", "umount /proc"):
            self.assertLess(steps.index(MOVE_DEV), steps.index(teardown))
        self.assertIn("umount /newroot/dev/pts", steps)
        self.assertNotIn("umount /dev", steps)

    def test_mountpoint_failure_enters_rescue(self):
        steps = self.assert_rescue(PREPARE)
        self.assertNotIn(MOVE_USERDATA, steps)
        self.assertNotIn(MOVE_DEV, steps)

    def test_userdata_move_failure_enters_rescue(self):
        steps = self.assert_rescue(MOVE_USERDATA)
        self.assertNotIn(MOVE_DEV, steps)

    def test_dev_move_failure_preserves_rescue_mounts(self):
        self.assert_rescue(MOVE_DEV)

    def test_optional_usb_setup_failure_still_hands_off(self):
        result, steps = self.handoff("setup_usb_rndis")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(steps[-1], "switch_root /newroot /sbin/init")


if __name__ == "__main__":
    unittest.main()
