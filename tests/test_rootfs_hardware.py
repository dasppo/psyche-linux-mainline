# SPDX-License-Identifier: GPL-3.0-only
import importlib.util
import os
import sys
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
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

    def test_modem_boot_payload_is_outside_the_hardware_overlay(self):
        self.write("lib/firmware/qcom/sdx55m/sbl1.mbn", b"payload")
        with self.assertRaisesRegex(ValueError, "Unexpected path"):
            hardware.check(self.source)

    def test_install_preserves_merged_usr_directory_links(self):
        dest = self.source.parent / 'rootfs'
        (dest / 'usr/lib').mkdir(parents=True)
        (dest / 'lib').symlink_to('usr/lib')
        hardware.install(self.source, dest)
        self.assertTrue((dest / 'lib').is_symlink())
        self.assertEqual((dest / hardware.PAS_FILES[0]).read_bytes(), b'payload')
        self.assertEqual((dest / hardware.SENSOR_PROGRAMS[0]).stat().st_mode & 0o777, 0o755)

    def test_install_resolves_absolute_merged_usr_link_inside_image(self):
        dest = self.source.parent / 'rootfs'
        (dest / 'usr/lib').mkdir(parents=True)
        (dest / 'lib').symlink_to('/usr/lib')
        hardware.install(self.source, dest)
        self.assertEqual((dest / 'lib').readlink().as_posix(), '/usr/lib')
        self.assertEqual((dest / 'usr' / hardware.PAS_FILES[0]).read_bytes(), b'payload')

    def test_refresh_keeps_existing_sensor_state_writable(self):
        dest = self.source.parent / 'rootfs'
        state = dest / hardware.SENSOR_SUBDIR / 'persist/registry/sns_reg_version'
        state.parent.mkdir(parents=True)
        state.write_bytes(b'previous registry')
        state.chmod(0o664)
        state.parent.chmod(0o775)
        hardware.install(self.source, dest)
        self.assertEqual(state.read_bytes(), b'payload')
        self.assertEqual(state.stat().st_mode & 0o777, 0o664)
        self.assertEqual(state.parent.stat().st_mode & 0o777, 0o775)
        firmware = dest / hardware.PAS_FILES[0]
        self.assertEqual(firmware.stat().st_mode & 0o777, 0o644)

    def test_install_rejects_directory_link_loops(self):
        dest = self.source.parent / 'rootfs'
        dest.mkdir()
        (dest / 'lib').symlink_to('lib')
        with self.assertRaisesRegex(ValueError, 'Unsafe rootfs destination'):
            hardware.install(self.source, dest)

    def test_install_rejects_directory_links_outside_rootfs(self):
        dest = self.source.parent / 'rootfs'
        dest.mkdir()
        outside = self.source.parent / 'outside'
        outside.mkdir()
        (dest / 'lib').symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'Unsafe rootfs destination'):
            hardware.install(self.source, dest)
        self.assertEqual(list(outside.iterdir()), [])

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
