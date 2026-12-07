# SPDX-License-Identifier: GPL-3.0-only
"""The first-boot CA refresh may only be marked done once it succeeded."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from shutil import which


ROOT = Path(__file__).resolve().parents[1]
BUILD = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
MARKER = 'cat > "$ROOTFS/etc/local.d/10-psyche-firstboot.start" <<\'FIRSTBOOT\'\n'
BODY = BUILD.split(MARKER, 1)[1].split("\nFIRSTBOOT\n", 1)[0] + "\n"


class FirstbootCaRefresh(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.etc = self.root / "etc"
        self.etc.mkdir()
        self.tools = self.root / "tools"
        self.tools.mkdir()
        (self.tools / "touch").symlink_to(which("touch"))
        self.bin = self.root / "without-tool"
        self.with_tool = self.root / "with-tool"
        for directory in (self.bin, self.with_tool):
            directory.mkdir()
            (directory / "touch").symlink_to(which("touch"))
        self.calls = self.root / "calls"
        # The script hardcodes /etc, so run a copy pointed at the test tree.
        self.script = self.root / "firstboot.sh"
        self.script.write_text(BODY.replace("/etc", str(self.etc)))

    def stub(self, status):
        tool = self.with_tool / "update-ca-certificates"
        tool.write_text(f"#!/bin/sh\nprintf 'run\\n' >> {self.calls}\nexit {status}\n")
        tool.chmod(0o755)

    def run_script(self, path=None):
        path = self.with_tool if path is None else path
        return subprocess.run(["/bin/sh", str(self.script)], capture_output=True, text=True,
                              timeout=30, env={"PATH": str(path), "HOME": str(self.root)})

    def marker(self):
        return self.etc / ".psyche-firstboot-done"

    def test_failure_leaves_the_marker_for_the_next_boot(self):
        self.stub(1)
        self.run_script()
        self.assertFalse(self.marker().exists())
        self.run_script()
        self.assertEqual(self.calls.read_text().count("run"), 2)
        self.assertFalse(self.marker().exists())

    def test_success_marks_the_boot_done(self):
        self.stub(0)
        self.run_script()
        self.assertTrue(self.marker().exists())
        self.assertEqual(self.calls.read_text().count("run"), 1)

    def test_marked_boot_does_not_run_the_tool_again(self):
        self.stub(0)
        self.marker().touch()
        self.run_script()
        self.assertFalse(self.calls.exists())

    def test_missing_tool_does_not_keep_the_boot_unmarked(self):
        self.run_script(path=self.bin)
        self.assertTrue(self.marker().exists())


if __name__ == "__main__":
    unittest.main()
