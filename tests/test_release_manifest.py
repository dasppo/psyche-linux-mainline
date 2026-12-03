# SPDX-License-Identifier: GPL-3.0-only
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import release_manifest
from verify_kernel_bundle import TOP


class ReleaseManifest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.bundle = self.base / "bundle"
        self.bundle.mkdir()
        (self.bundle / ".config").write_text("CONFIG_TEST=y\n")
        (self.bundle / release_manifest.DTB).write_bytes(b"dtb")
        (self.bundle / "kernel.release").write_text("7.2.0-psyche\n")
        (self.bundle / "source.commit").write_text("1" * 40 + "\n")
        (self.bundle / "Image").write_bytes(b"kernel")
        (self.bundle / "reboot-bootloader").write_bytes(b"helper")
        self.module = self.bundle / "modules/lib/modules/7.2.0-psyche/kernel/example.ko"
        self.module.parent.mkdir(parents=True)
        self.module.write_bytes(b"module")
        files = sorted([self.bundle / name for name in TOP] + [self.module])
        (self.bundle / "SHA256SUMS").write_text("".join(
            f"{release_manifest.file_digest(path)}  ./{path.relative_to(self.bundle)}\n"
            for path in files
        ))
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

    def test_create_rejects_modified_kernel_payloads(self):
        for path in (self.bundle / "Image", self.bundle / "reboot-bootloader", self.module):
            with self.subTest(payload=path.name):
                content = path.read_bytes()
                path.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                    release_manifest.create(
                        self.bundle, self.boot, self.rootfs, self.profile,
                        "2" * 40, "userspace-source-id", self.output)
                self.assertFalse(self.output.exists())
                path.write_bytes(content)

    def test_verify_rejects_modified_kernel_payloads(self):
        release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        for path in (self.bundle / "Image", self.bundle / "reboot-bootloader", self.module):
            with self.subTest(payload=path.name):
                content = path.read_bytes()
                path.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                    release_manifest.verify(self.output, self.bundle)
                path.write_bytes(content)

    def test_create_and_verify_reject_missing_modules(self):
        release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        self.module.unlink()
        with self.assertRaisesRegex(ValueError, "file list"):
            release_manifest.verify(self.output, self.bundle)
        with self.assertRaisesRegex(ValueError, "file list"):
            release_manifest.create(
                self.bundle, self.boot, self.rootfs, self.profile,
                "2" * 40, "userspace-source-id", self.output)

    def test_verify_without_bundle_retains_pair_checks(self):
        manifest = release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        self.assertEqual(release_manifest.verify(self.output), manifest)
        self.rootfs.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Rootfs image hash mismatch"):
            release_manifest.verify(self.output)

    def test_cli_rejects_modified_bundle_payload(self):
        release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        self.module.write_bytes(b"changed")
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools/release_manifest.py"), "verify",
             str(self.output), "--bundle", str(self.bundle)],
            capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Checksum mismatch", result.stderr)
        self.assertNotIn("[PASS]", result.stdout)

    def test_create_rejects_malformed_bundle_manifest(self):
        (self.bundle / "SHA256SUMS").write_text("manifest\n")
        with self.assertRaisesRegex(ValueError, "Malformed SHA256SUMS"):
            release_manifest.create(
                self.bundle, self.boot, self.rootfs, self.profile,
                "2" * 40, "userspace-source-id", self.output)


if __name__ == "__main__":
    unittest.main()
