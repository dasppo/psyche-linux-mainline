# SPDX-License-Identifier: GPL-3.0-only
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "tools/build_mainline_rootfs.sh"

GUARDED = {
    'stage_inside "$rootfs/etc/resolv.conf"':
        'printf \'# Managed by NetworkManager at runtime.\\n\' > "$rootfs/etc/resolv.conf"',
    'stage_inside "$rootfs/etc/psyche-desktop-profile.json"':
        'tools/desktop_profile.py" manifest "$desktop"',
    'stage_inside "$rootfs/etc/conf.d/$desktop_service"':
        'touch "$conf"',
    'stage_inside "$rootfs/etc/conf.d/hexagonrpcd-sdsp"':
        'cat > "$rootfs/etc/conf.d/hexagonrpcd-sdsp"',
}


def stage_snippet():
    """Return the staging guard embedded in the rootfs build script."""
    text = BUILD.read_text()
    marker = "<<'PYSTAGE'\n"
    start = text.index(marker) + len(marker)
    return text[start:text.index("\nPYSTAGE\n", start) + 1]


class StagingGuard(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.staging = self.root / "rootfs"
        (self.staging / "etc").mkdir(parents=True)

    def run_guard(self, target):
        script = self.root / "guard.py"
        script.write_text(stage_snippet())
        return subprocess.run([sys.executable, str(script), str(self.staging), str(target)],
                              capture_output=True, text=True, check=False)

    def test_accepts_a_destination_inside_the_staging_tree(self):
        result = self.run_guard(self.staging / "etc/psyche-desktop.conf")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_a_staging_directory_that_is_a_symlink(self):
        outside = self.root / "host-etc"
        outside.mkdir()
        (self.staging / "etc").rmdir()
        (self.staging / "etc").symlink_to(outside)
        result = self.run_guard(self.staging / "etc/psyche-desktop.conf")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Staging path escapes", result.stderr)

    def test_rejects_a_destination_reached_through_a_symlinked_parent(self):
        outside = self.root / "host-xdg"
        (outside / "conf.d").mkdir(parents=True)
        (self.staging / "etc/conf.d").symlink_to(outside / "conf.d")
        result = self.run_guard(self.staging / "etc/conf.d/sddm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Staging path escapes", result.stderr)

    def test_every_staged_write_is_guarded_before_it_happens(self):
        text = BUILD.read_text()
        for guard, write in GUARDED.items():
            self.assertLess(text.index(guard), text.index(write), guard)


if __name__ == "__main__":
    unittest.main()
