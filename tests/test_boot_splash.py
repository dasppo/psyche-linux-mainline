# SPDX-License-Identifier: GPL-3.0-only
"""Check the optional two-second initramfs splash without private image data."""

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
INIT = (ROOT / "kernel/initramfs/init").read_text()
BUILD = (ROOT / "tools/build_mainline_initramfs.sh").read_text()


def function(source, name):
    match = re.search(r"\n" + name + r"\(\) \{", source)
    if match is None:
        raise AssertionError(f"Missing function {name}")
    start, depth = match.end(), 1
    for end in range(start, len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return re.sub(r"\s+", " ", source[start:end]).strip()
    raise AssertionError(f"Unclosed function {name}")


class BootSplash(unittest.TestCase):
    def test_splash_runs_before_userdata_and_is_optional(self):
        self.assertIn("/splash.raw", INIT)
        self.assertIn("/dev/fb0", INIT)
        self.assertLess(INIT.index("show_splash\n"), INIT.index("PARTNAME=userdata"))
        self.assertIn("[ -f /splash.raw ] && [ -e /dev/fb0 ] || return 0", function(INIT, "show_splash"))

    def test_splash_uses_framebuffer_geometry_and_exact_size(self):
        block = function(INIT, "show_splash")
        self.assertIn("stride=$(cat /sys/class/graphics/fb0/stride)", block)
        self.assertIn("virtual=$(cat /sys/class/graphics/fb0/virtual_size)", block)
        self.assertIn("height=${virtual#*,}", block)
        self.assertIn("expected=$((stride * height))", block)
        self.assertIn('[ "$(stat -c %s /splash.raw)" = "$expected" ]', block)

    def test_splash_holds_two_seconds_and_restores_console(self):
        block = function(INIT, "show_splash")
        self.assertIn("dd if=/splash.raw of=/dev/fb0 bs=4096", block)
        self.assertIn("sleep 2", block)
        self.assertIn('dd if=/dev/zero of=/dev/fb0 bs="$stride" count="$height"', block)
        self.assertIn("saved=$(cat /proc/sys/kernel/printk)", block)
        self.assertIn("echo '0 4 1 7' > /proc/sys/kernel/printk", block)
        self.assertIn("echo '7 4 1 7' > /proc/sys/kernel/printk", block)
        self.assertIn('echo "$saved" > /proc/sys/kernel/printk', block)
        self.assertLess(block.index("sleep 2"), block.index("dd if=/dev/zero"))

    def test_build_stage_requires_regular_private_file(self):
        self.assertIn('if [[ -n "${PSYCHE_SPLASH_RAW:-}" ]]', BUILD)
        self.assertIn('[[ -f "$PSYCHE_SPLASH_RAW" && ! -L "$PSYCHE_SPLASH_RAW" ]]', BUILD)
        self.assertIn('install -m 0644 "$PSYCHE_SPLASH_RAW" "$staging/splash.raw"', BUILD)

    def test_public_tree_carries_no_splash_image(self):
        self.assertEqual(list(ROOT.rglob("*.raw")), [])
        self.assertNotIn("splash.jpg", INIT + BUILD)
        self.assertNotIn("splash.png", INIT + BUILD)


if __name__ == "__main__":
    unittest.main()
