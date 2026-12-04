# SPDX-License-Identifier: GPL-3.0-only
import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "nura_pmaports/rootfs/boot/usr/local/sbin/reboot-bootloader"
loader = importlib.machinery.SourceFileLoader("orderly_reboot", str(HELPER))
spec = importlib.util.spec_from_loader(loader.name, loader)
reboot = importlib.util.module_from_spec(spec)
loader.exec_module(reboot)


class OrderlyReboot(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.init = self.root / "init"
        self.init.write_bytes(b"ELF" + reboot.REBOOT_ACTIONS)
        self.inittab = self.root / "inittab"
        self.inittab.write_text("::shutdown:/sbin/openrc shutdown\n"
                                "::reboot:/sbin/openrc shutdown\n"
                                "::reboot:/usr/local/sbin/reboot-bootloader --finish\n")
        self.boot_id = self.root / "boot-id"
        self.boot_id.write_text("current-boot\n")
        self.raw = self.root / "raw"
        self.raw.write_bytes(b"ELF")
        self.raw.chmod(0o755)
        for key, value in (("STATE_DIRECTORY", self.state), ("INIT", self.init),
                           ("INITTAB", self.inittab), ("BOOT_ID", self.boot_id),
                           ("RAW_REBOOT", str(self.raw))):
            self.enterContext(mock.patch.object(reboot, key, value))
        original_fstat = os.fstat

        def root_owned(descriptor):
            fields = list(original_fstat(descriptor))
            fields[4] = 0
            return os.stat_result(fields)

        self.enterContext(mock.patch.object(reboot.os, "geteuid", return_value=0))
        self.enterContext(mock.patch.object(reboot.os, "fstat", side_effect=root_owned))
        self.run = self.enterContext(mock.patch.object(reboot.subprocess, "run"))
        self.execute = self.enterContext(mock.patch.object(reboot.os, "execv"))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def pending(self, content=b"current-boot\nbootloader\n"):
        self.state.mkdir(mode=0o700, exist_ok=True)
        request = self.state / "request"
        request.write_bytes(content)
        request.chmod(0o600)
        return request

    def test_bootloader_request_uses_init_and_is_consumed_once(self):
        def signal_init(*args, **kwargs):
            self.assertEqual((self.state / "request").read_bytes(), b"current-boot\nbootloader\n")
            self.assertEqual(stat.S_IMODE((self.state / "request").stat().st_mode), 0o600)
            with (self.state / "lock").open("r+b") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        self.run.side_effect = signal_init
        self.assertEqual(reboot.main(["bootloader"]), 0)
        self.run.assert_called_once_with(["/sbin/reboot"], check=True)
        self.execute.assert_not_called()
        self.assertEqual(reboot.main(["--finish"]), 0)
        self.execute.assert_called_once_with(str(self.raw), [str(self.raw), "bootloader"])
        self.assertFalse((self.state / "request").exists())
        self.assertEqual(reboot.main(["--finish"]), 0)
        self.assertEqual(self.execute.call_count, 1)

    def test_normal_entry_clears_a_previous_bootloader_request(self):
        request = self.pending()
        self.assertEqual(reboot.main([]), 0)
        self.assertFalse(request.exists())
        self.run.assert_called_once_with(["/sbin/reboot"], check=True)
        self.assertEqual(reboot.main(["--finish"]), 0)
        self.execute.assert_not_called()

    def test_failed_init_signal_clears_the_request(self):
        for error in (OSError("cannot execute"), subprocess.CalledProcessError(1, "reboot")):
            with self.subTest(error=error):
                self.run.side_effect = error
                self.assertEqual(reboot.main(["bootloader"]), 1)
                self.assertFalse((self.state / "request").exists())
                self.execute.assert_not_called()

    def test_failed_request_write_clears_partial_state(self):
        with mock.patch.object(reboot.os, "fsync", side_effect=OSError("write failed")):
            self.assertEqual(reboot.main(["bootloader"]), 1)
        self.assertFalse((self.state / "request").exists())
        self.run.assert_not_called()

    def test_finish_discards_stale_and_malformed_requests(self):
        for content in (b"other-boot\nbootloader\n", b"current-boot\npoweroff\n", b"x" * 1024):
            with self.subTest(content=content[:40]):
                request = self.pending(content)
                self.assertEqual(reboot.main(["--finish"]), 1)
                self.assertFalse(request.exists())
        self.execute.assert_not_called()

    def test_finish_removes_request_even_when_raw_helper_fails(self):
        request = self.pending()
        self.execute.side_effect = OSError("cannot execute")
        self.assertEqual(reboot.main(["--finish"]), 1)
        self.assertFalse(request.exists())

    def test_request_requires_reboot_action_support(self):
        self.init.write_bytes(b"sysinit\0wait\0once\0respawn\0askfirst\0"
                              b"ctrlaltdel\0shutdown\0restart\0")
        self.assertEqual(reboot.main(["bootloader"]), 1)
        self.assertFalse(self.state.exists())
        self.run.assert_not_called()

    def test_request_requires_ordered_shutdown_and_finish(self):
        for lines in ([], [reboot.FINISH_ACTION],
                      [reboot.FINISH_ACTION, reboot.SHUTDOWN_ACTION]):
            with self.subTest(lines=lines):
                self.inittab.write_text("".join(f"::reboot:{line}\n" for line in lines))
                self.assertEqual(reboot.main(["bootloader"]), 1)
                self.assertFalse(self.state.exists())
        self.run.assert_not_called()

    def test_request_requires_executable_raw_helper(self):
        self.raw.chmod(0o644)
        self.assertEqual(reboot.main(["bootloader"]), 1)
        self.run.assert_not_called()

    def test_request_requires_root(self):
        with mock.patch.object(reboot.os, "geteuid", return_value=1000):
            self.assertEqual(reboot.main(["bootloader"]), 1)
        self.assertFalse(self.state.exists())
        self.run.assert_not_called()

    def test_state_directory_symlink_is_rejected(self):
        target = self.root / "target"
        target.mkdir(mode=0o700)
        self.state.symlink_to(target)
        self.assertEqual(reboot.main(["bootloader"]), 1)
        self.assertEqual(list(target.iterdir()), [])
        self.run.assert_not_called()

    def test_public_state_directory_is_rejected(self):
        self.state.mkdir(mode=0o755)
        self.assertEqual(reboot.main(["bootloader"]), 1)
        self.run.assert_not_called()

    def test_finish_rejects_symlinks_and_public_request_files(self):
        request = self.pending()
        request.chmod(0o644)
        self.assertEqual(reboot.main(["--finish"]), 1)
        self.assertFalse(request.exists())
        target = self.root / "target"
        target.write_text("preserve")
        request.symlink_to(target)
        self.assertEqual(reboot.main(["--finish"]), 1)
        self.assertEqual(target.read_text(), "preserve")
        self.execute.assert_not_called()

    def test_finish_unbinds_bound_dwc3_controllers_before_raw_reboot(self):
        request = self.pending()
        driver_dir = self.root / "dwc3-qcom-legacy"
        driver_dir.mkdir()
        (driver_dir / "module").symlink_to(self.root / "mod")
        (driver_dir / "a6f8800.usb").symlink_to(self.root / "dev")
        unbind = driver_dir / "unbind"
        unbind.write_text("")
        calls = []

        def record_execv(path, argv):
            calls.append((unbind.read_text(), path, argv))

        self.execute.side_effect = record_execv
        with (mock.patch.object(reboot, "DWC3_QCOM_DRIVERS", (driver_dir, self.root / "missing")),
              mock.patch("time.sleep") as sleep_mock):
            self.assertEqual(reboot.main(["--finish"]), 0)
        self.assertFalse(request.exists())
        sleep_mock.assert_called_once_with(reboot.USB_UNBIND_SETTLE_SECONDS)
        self.assertEqual(calls, [("a6f8800.usb", str(self.raw), [str(self.raw), "bootloader"])])

    def test_finish_continues_if_usb_unbind_fails(self):
        self.pending()
        driver_dir = self.root / "dwc3-qcom-legacy"
        driver_dir.mkdir()
        (driver_dir / "a6f8800.usb").symlink_to(self.root / "dev")
        (driver_dir / "unbind").mkdir()
        with (mock.patch.object(reboot, "DWC3_QCOM_DRIVERS", (driver_dir,)),
              mock.patch("time.sleep") as sleep_mock):
            self.assertEqual(reboot.main(["--finish"]), 0)
        sleep_mock.assert_not_called()
        self.execute.assert_called_once_with(str(self.raw), [str(self.raw), "bootloader"])

    def test_rootfs_and_rescue_install_their_correct_reboot_paths(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn('::shutdown:/sbin/openrc shutdown\n', build)
        self.assertIn('::reboot:/sbin/openrc shutdown\n'
                      '::reboot:/usr/local/sbin/reboot-bootloader --finish\n', build)
        self.assertIn('\"$rootfs/usr/local/libexec/psyche-reboot-raw\"', build)
        rescue = (ROOT / "tools/build_mainline_initramfs.sh").read_text()
        self.assertIn('\"$bundle/reboot-bootloader\" \"$staging/sbin/reboot\"', rescue)


if __name__ == "__main__":
    unittest.main()
