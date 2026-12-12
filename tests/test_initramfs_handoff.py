# SPDX-License-Identifier: GPL-3.0-only
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


INIT = Path(__file__).resolve().parents[1] / "kernel/initramfs/init"
HANDOFF = INIT.read_text().split("# Execute the rootfs shell", 1)[1]
HANDOFF = "# Execute the rootfs shell" + HANDOFF
# BusyBox can prefer built-in applets over PATH. Always use the test executable.
SWITCH_ROOT = "exec switch_root /newroot /sbin/init"
if HANDOFF.count(SWITCH_ROOT) != 1:
    raise RuntimeError("Expected exactly one root handoff command")
HANDOFF = HANDOFF.replace(SWITCH_ROOT, 'exec "$SWITCH_ROOT" /newroot /sbin/init')
PROBE = "chroot /newroot /bin/sh -c exit 0"
SOURCE_PROBE = "chroot /newroot /bin/sh -c 'exit 0'"
BUSYBOX_EXECUTABLE = "chroot /newroot /bin/sh -c test -x /bin/busybox"
INIT_IS_BUSYBOX = "chroot /newroot /bin/sh -c test /sbin/init -ef /bin/busybox"
INIT_EXECUTABLE = "chroot /newroot /bin/sh -c test -x /sbin/init"
RELEASE = "chroot /newroot /bin/sh -c test -d /lib/modules/"
BUILD_ID = "chroot /newroot /bin/sh -c cat /etc/psyche-kernel-build-id 2>/dev/null"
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
    # Execute the actual inode/executable tests over a synthetic rootfs. This
    # distinguishes systemd + BusyBox from a BusyBox init without real chroot.
    case $4 in
        'exit 0') return "$PROBE_STATUS" ;;
        'test /sbin/init -ef /bin/busybox')
            test "$CHROOT_ROOT/sbin/init" -ef "$CHROOT_ROOT/bin/busybox" ;;
        'test -x /bin/busybox') test -x "$CHROOT_ROOT/bin/busybox" ;;
        'test -x /sbin/init') test -x "$CHROOT_ROOT/sbin/init" ;;
        'test -d /lib/modules/'*) return 0 ;;
        'cat /etc/psyche-kernel-build-id 2>/dev/null')
            [ -n "$CHROOT_BUILD_ID" ] && printf '%s\n' "$CHROOT_BUILD_ID" ;;
        *) return 99 ;;
    esac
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
# The initramfs refuses to hand off unless /etc/psyche-kernel-build-id is
# non-empty, so the harness must model a real bundle id instead of letting an
# unset variable compare "" against "".
build_id=${BUILD_ID:?the initramfs always pins a non-empty bundle id}
"""


class InitramfsHandoff(unittest.TestCase):
    def handoff(self, shell, fail_step="", probe_status=0, executor_status=0,
                missing_executor=False, build_id="bundle-1", chroot_build_id=None,
                init_kind="busybox", busybox_present=False, init_executable=True):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rootfs = root / "rootfs"
            init_target = rootfs / ("bin/busybox" if init_kind == "busybox"
                                    else "lib/systemd/systemd")
            init_target.parent.mkdir(parents=True)
            init_target.write_text("#!/bin/sh\nexit 0\n")
            init_target.chmod(0o755 if init_executable else 0o644)
            (rootfs / "sbin").mkdir()
            (rootfs / "sbin/init").symlink_to(os.path.relpath(init_target, rootfs / "sbin"))
            if init_kind != "busybox" and busybox_present:
                (rootfs / "bin").mkdir()
                (rootfs / "bin/busybox").write_text("#!/bin/sh\nexit 0\n")
                (rootfs / "bin/busybox").chmod(0o755)
            switch_root = root / "switch_root"
            if not missing_executor:
                switch_root.write_text(
                    '#!/bin/sh\nprintf "switch_root %s\\n" "$*" >> "$HANDOFF_LOG"\n'
                    'exit "$EXECUTOR_STATUS"\n'
                )
                switch_root.chmod(0o755)
            log = root / "steps"
            env = {**os.environ, "PATH": str(root), "HANDOFF_LOG": str(log),
                   "SWITCH_ROOT": str(switch_root), "FAIL_STEP": fail_step,
                   "PROBE_STATUS": str(probe_status), "EXECUTOR_STATUS": str(executor_status),
                   "CHROOT_ROOT": str(rootfs),
                   "CHROOT_BUILD_ID": chroot_build_id if chroot_build_id is not None
                   else (build_id or "")}
            if build_id is not None:
                env["BUILD_ID"] = build_id
            result = subprocess.run(
                [*shell, "-c", HARNESS + HANDOFF], cwd=root,
                env=env, capture_output=True, text=True, timeout=5,
            )
            return result, log.read_text().splitlines() if log.exists() else []

    def assert_rescue(self, shell, failure="", probe_status=0, **kwargs):
        result, steps = self.handoff(shell, failure, probe_status, **kwargs)
        self.assertEqual(result.returncode, 71, result.stderr)
        self.assertTrue(steps[-1].startswith("rescue "), steps)
        self.assertFalse(any(step.startswith("switch_root ") for step in steps), steps)
        self.assertFalse(any(step.startswith("umount ") for step in steps), steps)
        return steps

    def test_init_is_not_resolved_through_the_old_root(self):
        # Absolute init symlinks must be resolved by the new root's own init.
        self.assertNotRegex(INIT.read_text(), r"-x\s+['\"]?/newroot/sbin/init")

    def test_initramfs_does_not_assume_a_busybox_rootfs(self):
        # Debian, Ubuntu and Arch rootfs images boot systemd and ship no
        # /bin/busybox, so every chroot the initramfs performs must go through
        # the rootfs shell that all four families provide.
        source = INIT.read_text()
        self.assertNotIn("/newroot /bin/busybox", source)
        self.assertIn(SOURCE_PROBE, source)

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

    def test_busybox_rootfs_requires_the_busybox_init(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertLess(steps.index(PROBE), steps.index(INIT_IS_BUSYBOX))
                self.assertLess(steps.index(INIT_IS_BUSYBOX), steps.index(BUSYBOX_EXECUTABLE))
                self.assertNotIn(INIT_EXECUTABLE, steps)

    def test_systemd_rootfs_requires_its_init_with_or_without_busybox(self):
        for shell in SHELLS:
            for busybox_present in (False, True):
                with self.subTest(shell=shell, busybox_present=busybox_present):
                    result, steps = self.handoff(shell, init_kind='systemd', busybox_present=busybox_present)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertLess(steps.index(PROBE), steps.index(INIT_IS_BUSYBOX))
                    self.assertLess(steps.index(INIT_IS_BUSYBOX), steps.index(INIT_EXECUTABLE))
                    self.assertNotIn(BUSYBOX_EXECUTABLE, steps)

    def test_nonexecutable_busybox_init_enters_rescue(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                steps = self.assert_rescue(shell, init_executable=False)
                self.assertIn(INIT_IS_BUSYBOX, steps)
                self.assertIn(BUSYBOX_EXECUTABLE, steps)
                self.assertEqual(steps[-1], 'rescue rootfs BusyBox init cannot execute')
                self.assertNotIn(PREPARE, steps)
                self.assertNotIn(MOVE_USERDATA, steps)

    def test_systemd_init_that_is_not_executable_enters_rescue(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                steps = self.assert_rescue(shell, init_kind='systemd', init_executable=False)
                self.assertEqual(steps[-1], 'rescue rootfs init is missing or not executable')
                self.assertNotIn(PREPARE, steps)
                self.assertNotIn(MOVE_USERDATA, steps)

    def test_failed_teardown_is_reported_before_the_handoff(self):
        # Discarding every unmount failure hid a configfs gadget that was still
        # bound when the rootfs set up its own.
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell, fail_step="umount /sys/kernel/config")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("could not unmount /sys/kernel/config", result.stderr)
                self.assertEqual(steps[-1], "switch_root /newroot /sbin/init")

    def test_loader_failure_preserves_all_rescue_mounts(self):
        # 126/127 model a rootfs shell that cannot load its libc at all, which
        # must stop the handoff before any rescue mount has been moved.
        for shell in SHELLS:
            for status in (1, 126, 127):
                with self.subTest(shell=shell, status=status):
                    steps = self.assert_rescue(shell, probe_status=status)
                    self.assertEqual(steps[0], PROBE)
                    self.assertEqual(len(steps), 2, steps)
                    self.assertEqual(steps[-1], "rescue rootfs shell cannot execute")
                    self.assertNotIn("setup_usb_rndis", steps)
                    self.assertNotIn(PREPARE, steps)
                    self.assertNotIn(MOVE_USERDATA, steps)
                    self.assertNotIn(MOVE_DEV, steps)

    def test_rootfs_metadata_is_read_through_the_new_root(self):
        # A rootfs with lib -> /usr/lib can only be inspected through chroot;
        # testing /newroot/lib from the initramfs resolves against the wrong root.
        source = INIT.read_text()
        self.assertIn('chroot /newroot /bin/sh -c "test -d /lib/modules/$release"', source)
        self.assertIn("chroot /newroot /bin/sh -c 'cat /etc/psyche-kernel-build-id", source)
        self.assertNotRegex(source, r"-d\s+[\"']?/newroot/")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertLess(steps.index(PROBE), steps.index(RELEASE))
                self.assertLess(steps.index(RELEASE), steps.index("setup_usb_rndis"))
                self.assertIn(BUILD_ID, steps)

    def test_missing_kernel_modules_in_the_new_root_enters_rescue(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell, RELEASE)
                self.assertEqual(result.returncode, 71, result.stderr)
                self.assertEqual(steps[-1], "rescue rootfs kernel release or bundle ID does not match")
                self.assertIn("umount /newroot", steps)
                self.assertIn("umount /mnt/userdata", steps)
                self.assertNotIn(MOVE_USERDATA, steps)
                self.assertNotIn(MOVE_DEV, steps)

    def test_harness_refuses_to_hand_off_without_a_pinned_bundle_id(self):
        # An unset build_id would make the rootfs comparison "" != "" and pass
        # for any rootfs, so the fixture must fail loudly instead.
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, steps = self.handoff(shell, build_id=None)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("bundle id", result.stderr)
                self.assertFalse(any(step.startswith("switch_root ") for step in steps), steps)

    def test_stale_or_missing_rootfs_bundle_id_enters_rescue(self):
        # "bundle-0" is an older image; "" is a rootfs whose build-id file is
        # missing, which must not be mistaken for a match.
        for shell in SHELLS:
            for stale in ("bundle-0", ""):
                with self.subTest(shell=shell, rootfs=stale):
                    result, steps = self.handoff(shell, chroot_build_id=stale)
                    self.assertEqual(result.returncode, 71, result.stderr)
                    self.assertIn(BUILD_ID, steps)
                    self.assertEqual(
                        steps[-1], "rescue rootfs kernel release or bundle ID does not match")
                    self.assertIn("umount /newroot", steps)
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
