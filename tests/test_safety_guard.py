# SPDX-License-Identifier: GPL-3.0-only
"""Keep runtime framebuffer writes separate from offline device writes."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from assert_safety_guard import check_forbidden_writes


class OfflineWriteGuard(unittest.TestCase):
    def check_script(self, relative_path, content):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / relative_path
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text(content)
            return check_forbidden_writes(root)

    def test_initramfs_can_draw_and_clear_its_runtime_framebuffer(self):
        errors = self.check_script(
            "kernel/initramfs/init",
            'dd if=/splash.raw of=/dev/fb0 bs=4096\n'
            'dd if=/dev/zero of=/dev/fb0 bs="$stride" count="$height"\n',
        )
        self.assertEqual(errors, [])

    def test_other_scripts_cannot_write_framebuffer_devices(self):
        for script in ("tools/image.sh", "nura_pmaports/check", "kernel/initramfs/helper"):
            with self.subTest(script=script):
                self.assertTrue(self.check_script(script, "dd if=image of=/dev/fb0\n"))

    def test_runtime_exception_is_limited_to_the_exact_framebuffer(self):
        for destination in ("/dev/fb00", "/dev/fb0/other", "/dev/fb0${suffix}",
                            "/dev/fb0\u00a0suffix", "/dev/fb0\u2003suffix",
                            "/dev/block/example", "/dev/sda"):
            with self.subTest(destination=destination):
                self.assertTrue(self.check_script(
                    "kernel/initramfs/init", f"dd if=image of={destination}\n"))

    def test_framebuffer_write_does_not_hide_other_writes_on_the_same_line(self):
        cases = ("dd if=image of=/dev/fb0; dd if=image of=/dev/sda",
                 "dd if=image of=/dev/sda; dd if=image of=/dev/fb0",
                 "dd if=image of=/dev/fb0 of=/dev/sda",
                 "dd if=image of=/dev/fb0; fastboot flash boot image",
                 "dd if=image of=/dev/fb0; mkfs.ext4 /dev/sda")
        for command in cases:
            with self.subTest(command=command):
                self.assertTrue(self.check_script("kernel/initramfs/init", command + "\n"))


if __name__ == "__main__":
    unittest.main()
