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

    def test_device_writes_cannot_hide_behind_options_or_quotes(self):
        cases = (
            "fastboot -s 0000 flash boot image.img",
            "fastboot --slot b erase misc",
            "fastboot -S 65536 format userdata",
            "dd if=image of='/dev/sda'",
            'dd if=image of="/dev/block/by-name/boot"',
            "mkfs -t ext4 /dev/sda1",
            'mkfs.ext4 "/dev/sda1"',
            "mkfs.f2fs /dev/sda1",
        )
        for script in ("tools/image.sh", "nura_pmaports/check"):
            for command in cases:
                with self.subTest(script=script, command=command):
                    self.assertTrue(self.check_script(script, command + "\n"))

    def test_continued_commands_cannot_hide_a_device_write(self):
        cases = (
            "fastboot -s 0000 \\\n  flash boot image.img",
            "fastboot \\\n  erase misc",
            "dd if=image \\\n  of=/dev/sda",
            "mkfs.ext4 \\\n  /dev/sda1",
            "dd if=image of=/dev/fb0 \\\n  of=/dev/sda",
        )
        for command in cases:
            with self.subTest(command=command):
                self.assertTrue(self.check_script("tools/image.sh", command + "\n"))

    def test_continuation_reports_the_first_physical_line(self):
        errors = self.check_script(
            "tools/image.sh", "#!/bin/sh\ntrue\nfastboot -s 0000 \\\n  flash boot image.img\n")
        self.assertEqual(len(errors), 1)
        self.assertIn("tools/image.sh:3:", errors[0])

    def test_comments_stay_comments_across_a_continuation(self):
        errors = self.check_script(
            "tools/image.sh",
            "true\n# harmless \\\nfastboot flash boot image.img\n"
            "# dd if=image \\\nof=/dev/sda\necho done\n")
        self.assertEqual(errors, [])

    def test_framebuffer_exception_survives_a_continuation(self):
        errors = self.check_script(
            "kernel/initramfs/init",
            "dd if=/splash.raw \\\n  of=/dev/fb0 bs=4096\n"
            "dd if=image \\\n  of=/dev/sda\n")
        self.assertEqual(len(errors), 1)
        self.assertIn("kernel/initramfs/init:3:", errors[0])

    def test_read_only_flashes_and_image_outputs_are_not_reported(self):
        for command in ("fastboot -s 0000 boot image.img",
                        "fastboot getvar partition-size:boot",
                        "fastboot reboot",
                        "fastboot flash-size",
                        "dd if=/dev/fb0 of=image.raw",
                        "dd if=/dev/zero of=splash.raw bs=4096"):
            with self.subTest(command=command):
                self.assertEqual(self.check_script("tools/image.sh", command + "\n"), [])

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
