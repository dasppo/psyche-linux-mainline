# SPDX-License-Identifier: GPL-3.0-only
import contextlib
import errno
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
HELPER = ROOT / "shared/rootfs/usr/local/sbin/reboot-bootloader"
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
        self.drivers = (self.root / "dwc3-qcom-legacy", self.root / "dwc3-qcom")
        for key, value in (("STATE_DIRECTORY", self.state), ("INIT", self.init),
                           ("INITTAB", self.inittab), ("BOOT_ID", self.boot_id),
                           ("RAW_REBOOT", str(self.raw)),
                           ("DWC3_QCOM_DRIVERS", self.drivers)):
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
        self.sleep = self.enterContext(mock.patch("time.sleep"))
        self.trace = self.enterContext(mock.patch.object(reboot, "trace"))
        self.stderr = io.StringIO()
        self.enterContext(contextlib.redirect_stderr(self.stderr))

    def pending(self, content=b"current-boot\nbootloader\n"):
        self.state.mkdir(mode=0o700, exist_ok=True)
        request = self.state / "request"
        request.write_bytes(content)
        request.chmod(0o600)
        return request

    def usb_driver(self, index=0, controllers=("controller0",)):
        driver_dir = self.drivers[index]
        driver_dir.mkdir()
        (driver_dir / "unbind").write_text("")
        (driver_dir / "bind").write_text("")
        (driver_dir / "module").symlink_to(self.root / "module")
        for name in controllers:
            (driver_dir / name).symlink_to(self.root / "devices" / name)
        return driver_dir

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
        driver_dir = self.usb_driver()
        request = self.pending()
        with mock.patch.object(Path, "iterdir", side_effect=OSError("cannot enumerate")) as scan:
            self.assertEqual(reboot.main([]), 0)
            self.assertFalse(request.exists())
            self.run.assert_called_once_with(["/sbin/reboot"], check=True)
            self.assertEqual(reboot.main(["--finish"]), 0)
        scan.assert_not_called()
        self.assertEqual((driver_dir / "unbind").read_text(), "")
        self.sleep.assert_not_called()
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
        unbind = self.enterContext(mock.patch.object(reboot, "unbind_usb_controllers"))
        for content in (b"other-boot\nbootloader\n", b"current-boot\npoweroff\n", b"x" * 1024):
            with self.subTest(content=content[:40]):
                request = self.pending(content)
                self.assertEqual(reboot.main(["--finish"]), 1)
                self.assertFalse(request.exists())
        unbind.assert_not_called()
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
        self.state.mkdir(mode=0o700)
        # mkdir()'s mode is filtered by the caller's umask.
        self.state.chmod(0o755)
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

    def test_finish_returns_to_init_without_raw_handoff_if_usb_unbind_fails(self):
        request = self.pending()
        driver_dir = self.root / "dwc3-qcom-legacy"
        driver_dir.mkdir()
        (driver_dir / "a6f8800.usb").symlink_to(self.root / "dev")
        (driver_dir / "unbind").mkdir()
        with (mock.patch.object(reboot, "DWC3_QCOM_DRIVERS", (driver_dir,)),
              mock.patch("time.sleep") as sleep_mock):
            self.assertEqual(reboot.main(["--finish"]), 1)
        self.assertFalse(request.exists())
        self.assertIn(str(driver_dir / "a6f8800.usb"), self.stderr.getvalue())
        self.assertIn(os.strerror(errno.EISDIR), self.stderr.getvalue())
        sleep_mock.assert_not_called()
        self.execute.assert_not_called()
        self.assertEqual(reboot.main(["--finish"]), 0)
        self.execute.assert_not_called()

    def test_finish_with_absent_usb_drivers_uses_raw_bootloader_handoff(self):
        request = self.pending()
        self.assertEqual(reboot.main(["--finish"]), 0)
        self.assertFalse(request.exists())
        self.sleep.assert_not_called()
        self.execute.assert_called_once_with(str(self.raw), [str(self.raw), "bootloader"])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_finish_with_no_bound_controllers_allows_missing_unbind(self):
        driver_dir = self.usb_driver(controllers=())
        for has_unbind in (True, False):
            with self.subTest(has_unbind=has_unbind):
                if not has_unbind:
                    (driver_dir / "unbind").unlink()
                request = self.pending()
                self.execute.reset_mock()
                self.assertEqual(reboot.main(["--finish"]), 0)
                self.assertFalse(request.exists())
                self.assertEqual((driver_dir / "unbind").exists(), has_unbind)
                self.execute.assert_called_once_with(str(self.raw), [str(self.raw), "bootloader"])
        self.sleep.assert_not_called()
        self.assertEqual(self.stderr.getvalue(), "")

    def test_finish_reports_missing_unbind_for_a_bound_controller(self):
        driver_dir = self.usb_driver()
        unbind = driver_dir / "unbind"
        unbind.unlink()
        request = self.pending()
        self.assertEqual(reboot.main(["--finish"]), 1)
        self.assertFalse(request.exists())
        self.assertFalse(unbind.exists())
        self.assertIn(str(driver_dir / "controller0"), self.stderr.getvalue())
        self.assertIn(os.strerror(errno.ENOENT), self.stderr.getvalue())
        self.sleep.assert_not_called()
        self.execute.assert_not_called()

    def test_finish_reports_readonly_and_other_unbind_write_failures(self):
        driver_dir = self.usb_driver()
        unbind = driver_dir / "unbind"
        original_write = Path.write_text

        for code in (errno.EROFS, errno.EACCES, errno.EIO, errno.ENODEV, errno.EBUSY):
            with self.subTest(errno=code):
                request = self.pending()
                self.stderr.seek(0)
                self.stderr.truncate()

                def fail_unbind(path, data, *args, **kwargs):
                    if path == unbind:
                        raise OSError(code, os.strerror(code), str(path))
                    return original_write(path, data, *args, **kwargs)

                with mock.patch.object(Path, "write_text", fail_unbind):
                    self.assertEqual(reboot.main(["--finish"]), 1)
                self.assertFalse(request.exists())
                self.assertIn(str(driver_dir / "controller0"), self.stderr.getvalue())
                self.assertIn(os.strerror(code), self.stderr.getvalue())
                self.assertEqual(reboot.main(["--finish"]), 0)
        self.sleep.assert_not_called()
        self.execute.assert_not_called()

    def test_finish_reports_short_unbind_write(self):
        driver_dir = self.usb_driver()
        unbind = driver_dir / "unbind"
        original_write = Path.write_text

        def short_write(path, data, *args, **kwargs):
            if path == unbind:
                data = data[:-1]
            return original_write(path, data, *args, **kwargs)

        request = self.pending()
        with mock.patch.object(Path, "write_text", short_write):
            self.assertEqual(reboot.main(["--finish"]), 1)
        self.assertFalse(request.exists())
        self.assertIn("Incomplete USB controller unbind write", self.stderr.getvalue())
        self.sleep.assert_not_called()
        self.execute.assert_not_called()

    def test_finish_unbinds_all_controllers_in_both_drivers_before_raw_reboot(self):
        for index in range(2):
            self.usb_driver(index, ("controller1", "controller0"))
        request = self.pending()
        events = []
        original_write = Path.write_text

        def record_write(path, data, *args, **kwargs):
            events.append((path.parent.name, data))
            return original_write(path, data, *args, **kwargs)

        self.sleep.side_effect = lambda seconds: events.append(("settle", seconds))
        self.execute.side_effect = lambda path, argv: events.append(("raw", path, argv))
        with mock.patch.object(Path, "write_text", record_write):
            self.assertEqual(reboot.main(["--finish"]), 0)
        self.assertFalse(request.exists())
        self.assertEqual(events, [
            ("dwc3-qcom-legacy", "controller0"),
            ("dwc3-qcom-legacy", "controller1"),
            ("dwc3-qcom", "controller0"),
            ("dwc3-qcom", "controller1"),
            ("settle", reboot.USB_UNBIND_SETTLE_SECONDS),
            ("raw", str(self.raw), [str(self.raw), "bootloader"]),
        ])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_finish_reports_partial_teardown_and_attempts_remaining_controllers(self):
        for index in range(2):
            self.usb_driver(index, ("controller1", "controller0"))
        bindings = [driver / name for driver in self.drivers
                    for name in ("controller0", "controller1")]
        original_write = Path.write_text

        for failed in bindings:
            with self.subTest(failed=failed):
                request = self.pending()
                attempts = []
                self.stderr.seek(0)
                self.stderr.truncate()
                self.sleep.reset_mock()

                def record_write(path, data, *args, **kwargs):
                    binding = path.parent / data
                    attempts.append(binding)
                    if binding == failed:
                        raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
                    return original_write(path, data, *args, **kwargs)

                with mock.patch.object(Path, "write_text", record_write):
                    self.assertEqual(reboot.main(["--finish"]), 1)
                    self.assertEqual(reboot.main(["--finish"]), 0)
                self.assertEqual(attempts, bindings)
                self.assertFalse(request.exists())
                self.assertIn(str(failed), self.stderr.getvalue())
                self.assertIn(os.strerror(errno.EIO), self.stderr.getvalue())
                self.sleep.assert_called_once_with(reboot.USB_UNBIND_SETTLE_SECONDS)
                self.execute.assert_not_called()

    def test_finish_reports_every_failure_when_both_drivers_cannot_unbind(self):
        for index in range(2):
            self.usb_driver(index)
        request = self.pending()
        attempts = []
        failures = dict(zip(self.drivers, (errno.EROFS, errno.EBUSY)))

        def fail_write(path, data, *args, **kwargs):
            attempts.append(path.parent / data)
            code = failures[path.parent]
            raise OSError(code, os.strerror(code), str(path))

        with mock.patch.object(Path, "write_text", fail_write):
            self.assertEqual(reboot.main(["--finish"]), 1)
        self.assertEqual(attempts, [driver / "controller0" for driver in self.drivers])
        self.assertFalse(request.exists())
        for driver, code in failures.items():
            self.assertIn(str(driver / "controller0"), self.stderr.getvalue())
            self.assertIn(os.strerror(code), self.stderr.getvalue())
        self.sleep.assert_not_called()
        self.execute.assert_not_called()

    def test_finish_reports_driver_scan_failure_and_checks_the_other_driver(self):
        driver_dir = self.usb_driver()
        original_iterdir = Path.iterdir

        def fail_scan(path):
            if path == driver_dir:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
            return original_iterdir(path)

        for other_present in (False, True):
            with self.subTest(other_present=other_present):
                if other_present:
                    other_driver = self.usb_driver(1)
                request = self.pending()
                self.sleep.reset_mock()
                with mock.patch.object(Path, "iterdir", fail_scan):
                    self.assertEqual(reboot.main(["--finish"]), 1)
                self.assertFalse(request.exists())
                self.assertIn(str(driver_dir), self.stderr.getvalue())
                self.assertIn(os.strerror(errno.EACCES), self.stderr.getvalue())
                if other_present:
                    self.assertEqual((other_driver / "unbind").read_text(), "controller0")
                    self.sleep.assert_called_once_with(reboot.USB_UNBIND_SETTLE_SECONDS)
                else:
                    self.sleep.assert_not_called()
                self.execute.assert_not_called()

    def test_finish_reports_binding_inspection_failure_and_checks_other_controllers(self):
        driver_dir = self.usb_driver(controllers=("controller0", "controller1"))
        failed = driver_dir / "controller0"
        original_lstat = Path.lstat

        def fail_inspection(path, *args, **kwargs):
            if path == failed:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
            return original_lstat(path, *args, **kwargs)

        request = self.pending()
        with mock.patch.object(Path, "lstat", fail_inspection):
            self.assertEqual(reboot.main(["--finish"]), 1)
        self.assertFalse(request.exists())
        self.assertIn(str(failed), self.stderr.getvalue())
        self.assertIn(os.strerror(errno.EACCES), self.stderr.getvalue())
        self.assertEqual((driver_dir / "unbind").read_text(), "controller1")
        self.sleep.assert_called_once_with(reboot.USB_UNBIND_SETTLE_SECONDS)
        self.execute.assert_not_called()

    def test_finish_skips_a_binding_removed_before_inspection(self):
        driver_dir = self.usb_driver()
        binding = driver_dir / "controller0"
        original_lstat = Path.lstat

        def remove_binding(path, *args, **kwargs):
            if path == binding:
                path.unlink()
            return original_lstat(path, *args, **kwargs)

        request = self.pending()
        with mock.patch.object(Path, "lstat", remove_binding):
            self.assertEqual(reboot.main(["--finish"]), 0)
        self.assertFalse(request.exists())
        self.assertEqual((driver_dir / "unbind").read_text(), "")
        self.sleep.assert_not_called()
        self.execute.assert_called_once_with(str(self.raw), [str(self.raw), "bootloader"])
        self.assertEqual(self.stderr.getvalue(), "")

    def test_finish_records_unbind_and_settle_before_raw_exec(self):
        self.pending()
        self.usb_driver()
        events = []
        self.trace.side_effect = lambda stage, *detail: events.append(stage)
        self.sleep.side_effect = lambda seconds: events.append("sleep")
        self.execute.side_effect = lambda *args: events.append("exec")
        self.assertEqual(reboot.main(["--finish"]), 0)
        self.assertEqual(events, ["finish-enter", "finish-validated", "usb-unbind-begin",
                                  "usb-unbind-done", "usb-settle-begin", "sleep",
                                  "usb-settle-done", "usb-unbind-complete", "raw-exec", "exec"])

    def test_failed_unbind_records_failure_without_raw_exec(self):
        self.pending()
        driver = self.usb_driver()
        (driver / "unbind").unlink()
        self.assertEqual(reboot.main(["--finish"]), 1)
        stages = [call.args[0] for call in self.trace.call_args_list]
        self.assertIn("usb-unbind-error", stages)
        self.assertEqual(stages[-1], "finish-error")
        self.assertNotIn("usb-unbind-done", stages)
        self.assertNotIn("raw-exec", stages)

    def test_request_marker_precedes_init_signal(self):
        events = []
        self.trace.side_effect = lambda stage, *detail: events.append(stage)
        self.run.side_effect = lambda *args, **kwargs: events.append("signal")
        self.assertEqual(reboot.main(["bootloader"]), 0)
        self.assertEqual(events, ["request-enter", "request-ready", "pid1-signal", "signal"])

    def test_failed_raw_exec_is_distinguished_from_the_exec_attempt(self):
        self.pending()
        self.execute.side_effect = OSError(errno.ENOENT, "missing helper")
        self.assertEqual(reboot.main(["--finish"]), 1)
        self.assertEqual([call.args[0] for call in self.trace.call_args_list][-2:],
                         ["raw-exec", "finish-error"])

    def systemd(self):
        executable = self.root / "systemd"
        executable.write_bytes(b"ELF")
        self.init.unlink()
        self.init.symlink_to(executable)
        runtime = self.root / "systemd-runtime"
        runtime.mkdir()
        unit = self.root / "prepare.service"
        unit.write_bytes((ROOT / "services/systemd/etc/systemd/system/"
                         "psyche-reboot-prepare.service").read_bytes())
        enabled = self.root / "reboot.target.wants/prepare.service"
        enabled.parent.mkdir()
        enabled.symlink_to(unit)
        argument = runtime / "reboot-param"
        for key, value in (("SYSTEMD_RUNTIME", runtime), ("SYSTEMD_UNIT", unit),
                           ("SYSTEMD_ENABLED", enabled), ("SYSTEMD_REBOOT_ARGUMENT", argument)):
            self.enterContext(mock.patch.object(reboot, key, value))
        self.enterContext(mock.patch.object(reboot.os, "access", return_value=True))
        return argument, enabled

    def test_systemd_request_and_late_preparation_return_to_pid1(self):
        argument, _ = self.systemd()
        driver = self.usb_driver()
        self.assertEqual(reboot.main(["bootloader"]), 0)
        self.run.assert_called_once_with(
            [reboot.SYSTEMCTL, "reboot", "--reboot-argument=bootloader"], check=True)
        self.assertEqual((driver / "unbind").read_text(), "")
        argument.write_text("bootloader\n")
        self.assertEqual(reboot.main(["--prepare-systemd"]), 0)
        self.assertFalse((self.state / "request").exists())
        self.assertEqual((driver / "unbind").read_text(), "controller0")
        self.sleep.assert_called_once_with(reboot.USB_UNBIND_SETTLE_SECONDS)
        self.execute.assert_not_called()
        self.assertEqual(self.trace.call_args.args[0], "systemd-prepared")
        self.assertEqual(reboot.main(["--prepare-systemd"]), 0)
        self.assertEqual(self.sleep.call_count, 1)

    def test_systemd_normal_reboot_clears_request_without_usb_teardown(self):
        self.systemd()
        request = self.pending()
        with mock.patch.object(reboot, "unbind_usb_controllers") as unbind:
            self.assertEqual(reboot.main([]), 0)
            self.run.assert_called_once_with([reboot.SYSTEMCTL, "reboot"], check=True)
            self.assertFalse(request.exists())
            self.assertEqual(reboot.main(["--prepare-systemd"]), 0)
        unbind.assert_not_called()
        self.execute.assert_not_called()

    def test_systemd_preparation_requires_pid1_bootloader_argument(self):
        argument, _ = self.systemd()
        for value in (None, "", "recovery\n"):
            with self.subTest(value=value):
                if value is not None:
                    argument.write_text(value)
                request = self.pending()
                with mock.patch.object(reboot, "unbind_usb_controllers") as unbind:
                    self.assertEqual(reboot.main(["--prepare-systemd"]), 1)
                    self.assertFalse(request.exists())
                unbind.assert_not_called()
        self.execute.assert_not_called()

    def test_systemd_preparation_discards_a_stale_request(self):
        argument, _ = self.systemd()
        argument.write_text("bootloader\n")
        request = self.pending(b"other-boot\nbootloader\n")
        with mock.patch.object(reboot, "unbind_usb_controllers") as unbind:
            self.assertEqual(reboot.main(["--prepare-systemd"]), 1)
        self.assertFalse(request.exists())
        unbind.assert_not_called()
        self.execute.assert_not_called()

    def test_systemd_request_requires_enabled_late_shutdown_unit(self):
        _, enabled = self.systemd()
        enabled.unlink()
        self.assertEqual(reboot.main(["bootloader"]), 1)
        self.assertFalse(self.state.exists())
        self.run.assert_not_called()
        self.execute.assert_not_called()

    def test_systemd_failed_reboot_request_is_removed(self):
        self.systemd()
        self.run.side_effect = subprocess.CalledProcessError(1, "systemctl")
        self.assertEqual(reboot.main(["bootloader"]), 1)
        self.assertFalse((self.state / "request").exists())
        self.execute.assert_not_called()

    def test_shutdown_entries_cannot_use_the_other_init_system(self):
        self.assertEqual(reboot.main(["--prepare-systemd"]), 1)
        self.assertFalse(self.state.exists())
        self.systemd()
        self.assertEqual(reboot.main(["--finish"]), 1)
        self.assertFalse(self.state.exists())
        self.execute.assert_not_called()

    def test_rootfs_and_rescue_install_their_correct_reboot_paths(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn('::shutdown:/sbin/openrc shutdown\n', build)
        self.assertIn('::reboot:/sbin/openrc shutdown\n'
                      '::reboot:/usr/local/sbin/reboot-bootloader --finish\n', build)
        self.assertIn('\"$rootfs/usr/local/libexec/psyche-reboot-raw\"', build)
        rescue = (ROOT / "tools/build_mainline_initramfs.sh").read_text()
        self.assertIn('\"$bundle/reboot-bootloader\" \"$staging/sbin/reboot\"', rescue)


class RebootTrace(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.boot = self.root / "boot-id"
        self.boot.write_text("test-boot\n")
        self.devices = (self.root / "console", self.root / "pmsg")
        self.enterContext(mock.patch.object(reboot, "BOOT_ID", self.boot))
        self.enterContext(mock.patch.object(reboot, "TRACE_DEVICES", self.devices))

    def character_devices(self):
        for device in self.devices:
            device.touch()
        original = os.fstat

        def character(descriptor):
            fields = list(original(descriptor))
            fields[0] = stat.S_IFCHR | 0o600
            return os.stat_result(fields)

        self.enterContext(mock.patch.object(os, "fstat", side_effect=character))

    def test_missing_devices_are_not_created(self):
        self.assertFalse(reboot.trace("finish-enter"))
        self.assertFalse(any(device.exists() for device in self.devices))

    def test_regular_files_and_symlinks_are_not_written(self):
        self.devices[0].write_text("preserve")
        self.devices[1].symlink_to(self.devices[0])
        self.assertFalse(reboot.trace("finish-enter"))
        self.assertEqual(self.devices[0].read_text(), "preserve")

    def test_markers_include_boot_and_time_in_one_bounded_line(self):
        self.character_devices()
        with mock.patch.object(reboot.time, "monotonic_ns", return_value=42):
            self.assertTrue(reboot.trace("finish-enter", "bad\nline\r" + "x" * 900))
        for device in self.devices:
            data = device.read_bytes()
            self.assertTrue(data.startswith(b"reboot-bootloader boot=test-boot monotonic_ns=42 stage=finish-enter bad?line?"))
            self.assertLessEqual(len(data), 769)
            self.assertEqual(data.count(b"\n"), 1)

    def test_one_failed_backend_does_not_skip_the_other(self):
        self.character_devices()
        original = os.write
        calls = []

        def write(descriptor, data):
            calls.append(descriptor)
            if len(calls) == 1:
                raise OSError(errno.EIO, "simulated console failure")
            return original(descriptor, data)

        with mock.patch.object(os, "write", side_effect=write):
            self.assertTrue(reboot.trace("finish-enter"))
        self.assertEqual(len(calls), 2)
        self.assertIn("stage=finish-enter", self.devices[1].read_text())

    def test_short_write_and_missing_boot_id_do_not_raise(self):
        self.character_devices()
        self.boot.unlink()
        with mock.patch.object(os, "write", return_value=0):
            self.assertFalse(reboot.trace("finish-enter"))
        self.assertTrue(reboot.trace("finish-enter"))
        self.assertIn("boot=unknown", self.devices[0].read_text())


if __name__ == "__main__":
    unittest.main()
