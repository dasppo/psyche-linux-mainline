# SPDX-License-Identifier: GPL-3.0-only
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "nura_pmaports/rootfs/boot/usr/local/sbin/psyche-boot-success"
loader = importlib.machinery.SourceFileLoader("boot_success_health", str(HELPER))
spec = importlib.util.spec_from_loader(loader.name, loader)
health = importlib.util.module_from_spec(spec)
loader.exec_module(health)


class BootSuccessHealth(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = {
            "kernel_release": "test-kernel", "bundle_id": "a" * 64,
            "boot_sha256": hashlib.sha256(b"synthetic boot").hexdigest(),
            "rootfs_backing": "/images/desktop.img", "desktop_user": "desktop",
            "desktop_process": "test-desktop",
        }
        root_device = self.root.stat().st_dev
        self.device = f"{os.major(root_device)}:{os.minor(root_device)}"
        self.write("proc/device-tree/compatible", "xiaomi,psyche\0qcom,sm8250\0")
        self.write("proc/cmdline", "androidboot.slot_suffix=_b rootwait")
        self.write("proc/sys/kernel/random/boot_id", "synthetic-boot")
        self.write("proc/self/mountinfo", f"1 0 {self.device} / / rw - ext4 /dev/loop0 rw\n")
        self.write("etc/psyche-kernel-build-id", self.config["bundle_id"])
        self.write("etc/psyche-desktop-profile.json", json.dumps({"service": "display-manager"}))
        self.write(f"sys/dev/block/{self.device}/loop/backing_file", self.config["rootfs_backing"])
        partition = self.write("sys/devices/disks/sdb/sdb1/uevent", "PARTNAME=boot_b\n").parent
        (self.root / "sys/class/block").mkdir(parents=True)
        (self.root / "sys/class/block/sdb1").symlink_to(partition)
        self.write("dev/sdb1", "synthetic boot")
        self.write("proc/42/comm", "test-desktop")
        self.write("proc/42/stat", "42 (test-desktop) S 1 42 42 0 -1 4194560 0 0 0 0 0 0 0 0 20 0 1 0 1 0 0\n")
        self.addCleanup(patch.stopall)
        patch.object(health.os, "uname", return_value=SimpleNamespace(release="test-kernel")).start()
        patch.object(health.stat, "S_ISBLK", return_value=True).start()
        patch.object(health.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=os.getuid())).start()
        self.service = patch.object(health.subprocess, "run", return_value=SimpleNamespace(returncode=0)).start()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def check(self):
        return health.healthy_boot(self.config, self.root)

    def test_healthy_desktop_resolves_the_partition_parent(self):
        health.validate_config(self.config)
        disk, boot_id = self.check()
        self.assertEqual(disk, self.root / "dev/sdb")
        self.assertEqual(boot_id, "synthetic-boot")
        self.assertEqual(self.service.call_count, 4)

    def test_other_slot_rescue_or_ambiguous_slot_is_rejected(self):
        for command_line in ("androidboot.slot_suffix=_a", "androidboot.slot_suffix=_b psyche.rescue=1",
                             "androidboot.slot_suffix=_a androidboot.slot_suffix=_b"):
            with self.subTest(command_line=command_line):
                self.write("proc/cmdline", command_line)
                with self.assertRaises(ValueError):
                    self.check()

    def test_unknown_board_and_kernel_are_rejected(self):
        self.write("proc/device-tree/compatible", "example,board\0")
        with self.assertRaises(ValueError):
            self.check()
        self.write("proc/device-tree/compatible", "xiaomi,psyche\0")
        self.config["kernel_release"] = "different-kernel"
        with self.assertRaises(ValueError):
            self.check()

    def test_changed_boot_rootfs_or_bundle_is_rejected(self):
        for name, replacement in (("boot_sha256", "b" * 64),
                                  ("rootfs_backing", "/images/other.img"),
                                  ("bundle_id", "b" * 64)):
            with self.subTest(name=name):
                original = self.config[name]
                self.config[name] = replacement
                with self.assertRaises(ValueError):
                    self.check()
                self.config[name] = original

    def test_read_only_or_other_root_filesystem_is_rejected(self):
        for options, filesystem in (("ro", "ext4"), ("rw", "tmpfs")):
            with self.subTest(options=options, filesystem=filesystem):
                self.write("proc/self/mountinfo",
                           f"1 0 {self.device} / / {options} - {filesystem} /dev/loop0 {options}\n")
                with self.assertRaises(ValueError):
                    self.check()

    def test_missing_service_or_desktop_session_is_rejected(self):
        self.service.return_value.returncode = 1
        with self.assertRaises(RuntimeError):
            self.check()
        self.service.return_value.returncode = 0
        self.write("proc/42/comm", "other-session")
        with self.assertRaises(RuntimeError):
            self.check()

    def test_unreaped_desktop_is_rejected(self):
        # A zombie keeps its /proc entry and comm name after the desktop exits.
        self.write("proc/42/stat", "42 (test-desktop) Z 1 42 42 0 -1 4194560 0 0 0 0 0 0 0 0 20 0 1 0 1 0 0\n")
        with self.assertRaises(RuntimeError):
            self.check()
        self.assertEqual(self.service.call_count, 4)

    def test_duplicate_boot_labels_are_rejected(self):
        self.write("sys/class/block/another/uevent", "PARTNAME=boot_b\n")
        with self.assertRaises(ValueError):
            self.check()

    def test_missing_or_malformed_deployment_configuration_is_rejected(self):
        for name in self.config:
            with self.subTest(name=name):
                config = dict(self.config)
                del config[name]
                with self.assertRaises(ValueError):
                    health.validate_config(config)
        for config in (None, [], "configuration"):
            with self.subTest(config=config), self.assertRaises(ValueError):
                health.validate_config(config)
        for value in (None, 42, ["a" * 64]):
            with self.subTest(checksum=value), self.assertRaises(ValueError):
                health.validate_config(dict(self.config, boot_sha256=value))

    def test_timed_out_service_is_retried_without_marking(self):
        arguments = ["psyche-boot-success", "--config", "unused", "--state-directory", "unused"]
        with patch.object(health.sys, "argv", arguments), \
                patch.object(health, "read_config", return_value=self.config), \
                patch.object(health, "healthy_boot", side_effect=subprocess.TimeoutExpired("rc-service", 5)), \
                patch.object(health.time, "monotonic", side_effect=[0, 0, 120]), \
                patch.object(health.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "health checks did not pass"):
                health.main()
        sleep.assert_called_once_with(1)

    def test_service_creates_state_directory_and_passes_configuration(self):
        patch.stopall()
        service = HELPER.parents[3] / "etc/init.d/psyche-boot-success"
        script = service.read_text()
        for name in ("/etc", "/usr/local/sbin", "/var/lib"):
            script = script.replace(name, str(self.root / name.lstrip("/")))
        self.write("etc/psyche-boot-success.json", "{}")
        (self.root / "var/lib").mkdir(parents=True)
        arguments = self.root / "service-arguments"
        helper = self.write("usr/local/sbin/psyche-boot-success",
                            '#!/bin/sh\nprintf "%s\\n" "$@" > "' + str(arguments) + '"\n')
        helper.chmod(0o755)
        definitions = 'checkpath() { mkdir -m 0700 -- "$6"; }\nebegin() { :; }\neend() { return "$1"; }\n'
        result = subprocess.run(["sh", "-c", definitions + script + "\nstart\n"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(arguments.read_text().splitlines(),
                         ["--config", str(self.root / "etc/psyche-boot-success.json"),
                          "--state-directory", str(self.root / "var/lib/psyche-boot-success")])
        self.assertEqual((self.root / "var/lib/psyche-boot-success").stat().st_mode & 0o777, 0o700)

    def test_interrupted_confirmation_reuses_journal_across_boots(self):
        state = self.root / "confirmation"
        state.mkdir(mode=0o700)
        calls = []

        def mark(disk, label, backup, apply):
            self.assertEqual((disk, label, apply), (Path("disk"), "boot_b", True))
            calls.append(backup)
            if len(calls) == 1:
                backup.mkdir(mode=0o700)
                (backup / "journal.json").write_text("original metadata")
                raise OSError("interrupted")
            self.assertEqual((backup / "journal.json").read_text(), "original metadata")
            return {"status": "marked_successful"}

        with patch.dict(health.sys.modules, {"qcom_boot_success": SimpleNamespace(mark_successful=mark)}):
            with self.assertRaises(OSError):
                health.confirm_boot(Path("disk"), "first-boot", state)
            self.assertEqual(health.confirm_boot(Path("disk"), "second-boot", state),
                             {"status": "marked_successful"})
        self.assertEqual(calls, [state / "pending", state / "pending"])
        self.assertFalse((state / "pending").exists())
        self.assertEqual((state / "second-boot/journal.json").read_text(), "original metadata")

    def test_already_successful_confirmation_does_not_create_backups(self):
        state = self.root / "confirmation"
        state.mkdir(mode=0o700)
        writer = SimpleNamespace(mark_successful=lambda *args, **kwargs: {"status": "already_successful"})
        with patch.dict(health.sys.modules, {"qcom_boot_success": writer}):
            self.assertEqual(health.confirm_boot(Path("disk"), "current-boot", state),
                             {"status": "already_successful"})
        self.assertEqual(list(state.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
