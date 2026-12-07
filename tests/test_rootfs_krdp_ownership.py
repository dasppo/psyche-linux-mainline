# SPDX-License-Identifier: GPL-3.0-only
"""Run the krdp ownership stage of the rootfs assembly without root privileges."""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "tools/build_mainline_rootfs.sh"


def ownership_snippet():
    """Return the desktop-home and krdp ownership block from the build script."""
    text = BUILD.read_text()
    match = re.search(
        r'^mkdir -p "\$desktop_home".*\n'
        r'if \[ -d "\$ROOTFS/etc/psyche-krdp" \]; then\n'
        r'(?:.*\n)*?'
        r'fi\n'
        r'if \[ -d "\$ROOTFS/etc/skel" \]',
        text,
        re.MULTILINE,
    )
    if not match:
        raise AssertionError("rootfs ownership stage is missing or was reworded")
    return match.group(0).rsplit('if [ -d "$ROOTFS/etc/skel" ]', 1)[0]


class KrdpOwnershipStage(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.rootfs = self.root / "rootfs"
        (self.rootfs / "etc").mkdir(parents=True)
        self.log = self.root / "chown.log"
        stub_dir = self.root / "bin"
        stub_dir.mkdir()
        stub = stub_dir / "chown"
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CHOWN_LOG"\n')
        stub.chmod(0o755)
        self.env = dict(os.environ)
        self.env.update(
            PATH=f"{stub_dir}:{os.environ['PATH']}",
            ROOTFS=str(self.rootfs),
            CHOWN_LOG=str(self.log),
            desktop_home=str(self.rootfs / "home/psyche"),
        )

    def run_snippet(self):
        script = self.root / "ownership.sh"
        script.write_text(ownership_snippet() + 'printf "stage-complete\\n"\n')
        return subprocess.run(["bash", "-euo", "pipefail", str(script)],
                              capture_output=True, text=True, check=False, env=self.env)

    def chown_log(self):
        return self.log.read_text() if self.log.exists() else ""

    def test_absent_krdp_directory_does_not_abort_the_stage(self):
        result = self.run_snippet()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stage-complete", result.stdout)
        self.assertNotIn("psyche-krdp", self.chown_log())

    def test_present_krdp_directory_is_handed_to_the_desktop_user(self):
        krdp = self.rootfs / "etc/psyche-krdp"
        krdp.mkdir()
        result = self.run_snippet()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"1000:1000 {krdp}", self.chown_log())


if __name__ == "__main__":
    unittest.main()
