# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the splash with only commands exposed by the initramfs builder."""

import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
INIT = (ROOT / "kernel/initramfs/init").read_text()
BUILD = (ROOT / "tools/build_mainline_initramfs.sh").read_text()
SPLASH = "show_splash() {" + INIT.split("show_splash() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
APPLETS = shlex.split(re.search(r"applets=\((.*?)\)", BUILD, re.S).group(1))


class SplashRuntime(unittest.TestCase):
    def run_splash(self, *, missing=False, wrong_size=False, fail_write=False, fail_clear=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = root / "bin"
            commands.mkdir()
            for name in APPLETS:
                executable = shutil.which(name)
                if executable:
                    (commands / name).symlink_to(executable)

            # Deliberately use a framebuffer size that is not page aligned.
            stride, height = 44, 9
            pixels = bytes(range(198)) * 2
            framebuffer = root / "framebuffer"
            framebuffer.write_bytes(b"x" * len(pixels))
            paths = {
                "/splash.raw": root / "splash",
                "/dev/fb0": framebuffer,
                "/sys/class/graphics/fb0/stride": root / "stride",
                "/sys/class/graphics/fb0/virtual_size": root / "virtual_size",
                "/proc/sys/kernel/printk": root / "printk",
            }
            paths["/sys/class/graphics/fb0/stride"].write_text(f"{stride}\n")
            paths["/sys/class/graphics/fb0/virtual_size"].write_text(f"11,{height}\n")
            paths["/proc/sys/kernel/printk"].write_text("4 4 1 7\n")
            if not missing:
                paths["/splash.raw"].write_bytes(pixels[:-1] if wrong_size else pixels)
            source = SPLASH
            for original, replacement in paths.items():
                source = source.replace(original, str(replacement))
            # Observe the displayed pixels at the hold point without waiting.
            harness = 'sleep() { [ "$1" = 2 ] && cp "$FRAMEBUFFER" "$SNAPSHOT"; }\n'
            if fail_write:
                harness += "dd() { return 1; }\n"
            elif fail_clear:
                harness += 'dd() { [ "$1" != if=/dev/zero ] && command dd "$@"; }\n'
            result = subprocess.run(
                ["/bin/sh", "-c", harness + source + "show_splash\nprintf 'continued\\n'"],
                env={**os.environ, "PATH": str(commands),
                     "FRAMEBUFFER": str(framebuffer), "SNAPSHOT": str(root / "snapshot")},
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "continued\n")
            snapshot = root / "snapshot"
            return {
                "pixels": pixels,
                "displayed": snapshot.read_bytes() if snapshot.exists() else None,
                "cleared": framebuffer.read_bytes(),
                "printk": paths["/proc/sys/kernel/printk"].read_text(),
            }

    def test_packaged_commands_display_image_before_hold(self):
        # BusyBox standalone shells may resolve built-in applets without links;
        # also require the explicit entry for shells using external commands.
        self.assertIn("dd", APPLETS)
        state = self.run_splash()
        self.assertEqual(state["displayed"], state["pixels"])
        self.assertEqual(state["printk"], "7 4 1 7\n")

    def test_clear_writes_exact_framebuffer_size(self):
        state = self.run_splash()
        self.assertEqual(state["cleared"], bytes(len(state["pixels"])))

    def test_absent_image_leaves_console_and_framebuffer_untouched(self):
        state = self.run_splash(missing=True)
        self.assertIsNone(state["displayed"])
        self.assertEqual(state["cleared"], b"x" * len(state["pixels"]))
        self.assertEqual(state["printk"], "4 4 1 7\n")

    def test_wrong_image_size_leaves_console_and_framebuffer_untouched(self):
        state = self.run_splash(wrong_size=True)
        self.assertIsNone(state["displayed"])
        self.assertEqual(state["cleared"], b"x" * len(state["pixels"]))
        self.assertEqual(state["printk"], "4 4 1 7\n")

    def test_failed_clear_restores_console_and_continues(self):
        state = self.run_splash(fail_clear=True)
        self.assertEqual(state["displayed"], state["pixels"])
        self.assertEqual(state["cleared"], state["pixels"])
        self.assertEqual(state["printk"], "7 4 1 7\n")

    def test_failed_write_restores_console_without_holding(self):
        state = self.run_splash(fail_write=True)
        self.assertIsNone(state["displayed"])
        self.assertEqual(state["printk"], "4 4 1 7\n")


if __name__ == "__main__":
    unittest.main()
