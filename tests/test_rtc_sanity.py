# SPDX-License-Identifier: GPL-3.0-only
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SERVICE = (Path(__file__).resolve().parents[1] / "nura_pmaports/device/testing"
           / "device-xiaomi-psyche/90-psyche-rtc-sanity.sh")
IMAGE_TIME = 1_700_000_000
DAY = 86400

# Run each boot in the target shell with a private clock. No system date
# command is invoked, including when the service tries to change the time.
SHELL = """
. "$1"
einfo() { echo "$*"; }
eerror() { echo "$*" >&2; }
date() {
    case "$*" in
        "-u +%s") cat clock ;;
        "-u -s @"*)
            echo "${3#@}" >> writes
            case "$set_result" in
                fail) return 1 ;;
                ignored) return 0 ;;
                ok) echo "${3#@}" > clock ;;
            esac ;;
        *) return 1 ;;
    esac
}
set_result=$2
restore_clock image drift
"""


class RtcSanityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stamp("image", IMAGE_TIME)

    def stamp(self, name, epoch, content="data"):
        path = self.root / name
        path.write_text(content)
        os.utime(path, (epoch, epoch))

    def boot(self, now, set_result="ok", *, writes=(), success=True):
        (self.root / "clock").write_text(str(now))
        log = self.root / "writes"
        log.unlink(missing_ok=True)
        result = subprocess.run(["sh", "-c", SHELL, "sh", SERVICE, set_result],
                                cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        self.assertEqual(log.read_text().splitlines() if log.exists() else [],
                         [str(epoch) for epoch in writes])
        expected = writes[-1] if success and writes else now
        self.assertEqual(int((self.root / "clock").read_text()), expected)

    def test_first_boot_with_reset_or_far_future_rtc(self):
        for now in (0, IMAGE_TIME - DAY, IMAGE_TIME + 64 * 365 * DAY):
            with self.subTest(now=now):
                self.boot(now, writes=[IMAGE_TIME])

    def test_recent_drift_timestamp_restores_offline_clock(self):
        recent = IMAGE_TIME + 10 * DAY
        self.stamp("drift", recent)
        self.boot(IMAGE_TIME + DAY, writes=[recent])
        self.boot(0, writes=[recent])

    def test_preserves_clock_at_or_above_floor(self):
        self.stamp("drift", IMAGE_TIME + DAY)
        for now in (IMAGE_TIME + DAY, IMAGE_TIME + 2 * DAY):
            with self.subTest(now=now):
                self.boot(now)

    def test_unusable_drift_file_falls_back_to_image(self):
        for stamp, content in ((IMAGE_TIME - DAY, "old"), (IMAGE_TIME + DAY, ""),
                               (IMAGE_TIME + 64 * 365 * DAY, "future")):
            with self.subTest(stamp=stamp, content=content):
                self.stamp("drift", stamp, content)
                self.boot(0, writes=[IMAGE_TIME])

    def test_propagates_set_error(self):
        self.boot(0, "fail", writes=[IMAGE_TIME], success=False)

    def test_detects_set_that_returns_success_without_setting_clock(self):
        self.boot(0, "ignored", writes=[IMAGE_TIME], success=False)

    def test_missing_image_reference_fails_without_setting_clock(self):
        (self.root / "image").unlink()
        self.boot(0, success=False)
