# SPDX-License-Identifier: GPL-3.0-only
import json
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import release_manifest


class ReleaseManifest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.bundle = self.base / "bundle"
        self.bundle.mkdir()
        (self.bundle / ".config").write_text("CONFIG_TEST=y\n")
        (self.bundle / release_manifest.DTB).write_bytes(b"dtb")
        (self.bundle / "SHA256SUMS").write_text("manifest\n")
        (self.bundle / "kernel.release").write_text("7.2.0-psyche\n")
        (self.bundle / "source.commit").write_text("1" * 40 + "\n")
        self.boot = self.base / "psyche-boot-v2.img"
        self.rootfs = self.base / "psyche-rootfs.img"
        self.profile = self.base / "desktop-profile.json"
        self.boot.write_bytes(b"boot")
        self.rootfs.write_bytes(b"rootfs")
        self.profile.write_text(json.dumps({"schema": 1, "desktop": "kde"}) + "\n")
        self.output = self.base / "compatibility.json"

    def test_create_and_verify(self):
        manifest = release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        verified = release_manifest.verify(self.output, self.bundle)
        self.assertEqual(verified, manifest)
        self.assertEqual(manifest["rootfs"]["desktop"], "kde")
        self.assertEqual(manifest["rootfs"]["userspace_commit"], "2" * 40)
        self.assertEqual(manifest["kernel"]["bundle_id"],
                         release_manifest.file_digest(self.bundle / "SHA256SUMS"))

    def test_verify_rejects_tampered_rootfs(self):
        release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        self.rootfs.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Rootfs image hash mismatch"):
            release_manifest.verify(self.output, self.bundle)


if __name__ == "__main__":
    unittest.main()
