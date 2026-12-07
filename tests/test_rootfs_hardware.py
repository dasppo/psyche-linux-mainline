# SPDX-License-Identifier: GPL-3.0-only
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("rootfs_hardware", ROOT / "tools/rootfs_hardware.py")
hardware = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hardware)


class HardwareOverlay(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name) / "hardware"
        self.source.mkdir()
        for name in hardware.REQUIRED_FILES:
            self.write(name, b"payload")
        for name in hardware.REQUIRED_DIRS:
            self.write(f"{name}/entry", b"payload")
        self.addCleanup(self.chmod, self.source, 0o755)

    def chmod(self, path, mode):
        for root, directories, files in os.walk(path):
            for name in directories:
                os.chmod(Path(root) / name, 0o755)
        os.chmod(path, mode)

    def write(self, name, content):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_complete_hardware_tree_is_accepted(self):
        self.write("vendor/etc/sensors/registry.bin", b"payload")
        self.check(hardware.check(self.source))

    def test_unexpected_path_and_symlink_are_rejected(self):
        self.write("usr/share/qcom/sm8250/xiaomi/psyche/sensors/notes.txt", b"payload")
        with self.assertRaises(ValueError):
            hardware.check(self.source)
        (self.source / "usr/share/qcom/sm8250/xiaomi/psyche/sensors/notes.txt").unlink()
        self.write("vendor/etc/sensors/registry.bin", b"payload")
        (self.source / "vendor/etc/sensors/link").symlink_to(self.source / hardware.REQUIRED_FILES[0])
        with self.assertRaises(ValueError):
            hardware.check(self.source)

    def test_unreadable_subtree_is_not_silently_dropped(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        self.write("vendor/etc/sensors/registry.bin", b"payload")
        os.chmod(self.source / "vendor/etc/sensors", 0o000)
        with self.assertRaises(OSError):
            hardware.check(self.source)

    def test_missing_or_empty_payload_is_rejected(self):
        (self.source / hardware.REQUIRED_FILES[0]).write_bytes(b"")
        with self.assertRaises(ValueError):
            hardware.check(self.source)

    def check(self, entries):
        self.assertEqual(entries, sorted(entries))


if __name__ == "__main__":
    unittest.main()
