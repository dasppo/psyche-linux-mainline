# SPDX-License-Identifier: GPL-3.0-only
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import desktop_profile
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
        self.write_profile("kde")
        self.output = self.base / "compatibility.json"

    def write_profile(self, desktop, distro="alpine"):
        self.profile.write_text(json.dumps(
            desktop_profile.manifest(desktop, distro), indent=2, sort_keys=True) + "\n")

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

    def test_manifest_records_the_distribution_that_produced_the_rootfs(self):
        self.write_profile("console", "arch")
        manifest = release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output, "arch")
        self.assertEqual(manifest["rootfs"]["distro"], "arch")
        self.assertEqual(manifest["rootfs"]["desktop"], "console")
        self.assertEqual(release_manifest.verify(self.output)["rootfs"]["distro"], "arch")

    def test_create_rejects_a_desktop_unavailable_on_the_distribution(self):
        with self.assertRaisesRegex(ValueError, "arch: desktop 'kde' is unavailable"):
            release_manifest.create(
                self.bundle, self.boot, self.rootfs, self.profile,
                "2" * 40, "userspace-source-id", self.output, "arch")
        self.assertFalse(self.output.exists())

    def test_verify_rejects_a_desktop_unavailable_on_the_distribution(self):
        self.write_profile("console", "arch")
        release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output, "arch")
        manifest = json.loads(self.output.read_text())
        manifest["rootfs"]["desktop"] = "kde"
        self.output.write_text(json.dumps(manifest) + "\n")
        with self.assertRaisesRegex(ValueError, "arch: desktop 'kde' is unavailable"):
            release_manifest.verify(self.output)

    def test_create_rejects_a_noncanonical_desktop_profile(self):
        profile = desktop_profile.manifest("kde")
        profile["packages"].append("unexpected-package")
        self.profile.write_text(json.dumps(profile) + "\n")
        with self.assertRaisesRegex(ValueError, "does not match the registered profile"):
            release_manifest.create(
                self.bundle, self.boot, self.rootfs, self.profile,
                "2" * 40, "userspace-source-id", self.output)

    def test_the_record_of_offline_inputs_is_bound_to_the_pair(self):
        self.write_profile("console", "arch")
        record = self.base / "build-inputs.json"
        record.write_text(json.dumps(
            {"schema": 1, "family": "pacman", "distro": "arch",
             "inputs": [{"role": "base", "file": "base.tar.gz", "bytes": 4, "sha256": "0" * 64}]}) + "\n")
        manifest = release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output, "arch",
            build_inputs=record)
        self.assertEqual(manifest["rootfs"]["build_inputs"]["file"], "build-inputs.json")
        self.assertEqual(manifest["rootfs"]["build_inputs"]["sha256"],
                         release_manifest.file_digest(record))
        self.assertEqual(release_manifest.verify(self.output)["rootfs"]["build_inputs"]["file"],
                         "build-inputs.json")

    def test_a_changed_input_record_no_longer_verifies(self):
        self.write_profile("console", "arch")
        # The record is why a later build can be compared with this one, so a
        # modified record must fail the same way a modified image does.
        record = self.base / "build-inputs.json"
        record.write_text(json.dumps({"schema": 1, "family": "pacman", "distro": "arch",
                                      "inputs": []}) + "\n")
        release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output, "arch",
            build_inputs=record)
        record.write_text(json.dumps({"schema": 1, "family": "pacman", "distro": "arch",
                                      "inputs": [{"role": "base"}]}) + "\n")
        with self.assertRaises(ValueError):
            release_manifest.verify(self.output)

    def test_a_manifest_without_the_record_still_verifies(self):
        # Images assembled before the record existed keep working.
        release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        manifest = release_manifest.verify(self.output)
        self.assertNotIn("build_inputs", manifest["rootfs"])

    def test_legacy_alpine_label_still_verifies(self):
        # Manifests written before the distribution registry recorded this label
        # and are still the ones describing deployed images.
        release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        document = json.loads(self.output.read_text())
        self.assertEqual(document["rootfs"]["distro"], "alpine-nura")
        self.assertEqual(release_manifest.verify(self.output)["rootfs"]["distro"], "alpine-nura")

    def test_verify_rejects_an_unknown_distribution(self):
        release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        document = json.loads(self.output.read_text())
        document["rootfs"]["distro"] = "not-a-distribution"
        self.output.write_text(json.dumps(document) + "\n")
        with self.assertRaises(ValueError) as caught:
            release_manifest.verify(self.output)
        self.assertIn("Unknown distribution", str(caught.exception))

    def test_create_rejects_an_unknown_distribution(self):
        with self.assertRaises(ValueError) as caught:
            release_manifest.create(
                self.bundle, self.boot, self.rootfs, self.profile,
                "2" * 40, "userspace-source-id", self.output, "fedora")
        self.assertIn("unsupported distribution", str(caught.exception))

    def test_create_rejects_an_artifact_outside_the_manifest_directory(self):
        nested = self.base / "artifacts"
        nested.mkdir()
        boot = nested / self.boot.name
        boot.write_bytes(self.boot.read_bytes())
        with self.assertRaisesRegex(ValueError, "must be stored next to the manifest"):
            release_manifest.create(
                self.bundle, boot, self.rootfs, self.profile,
                "2" * 40, "userspace-source-id", self.output)

    def test_create_rejects_artifacts_that_would_share_a_name(self):
        rootfs = self.base / self.boot.name
        rootfs.write_bytes(self.rootfs.read_bytes())
        with self.assertRaisesRegex(ValueError, "must have distinct names"):
            release_manifest.create(
                self.bundle, self.boot, rootfs, self.profile,
                "2" * 40, "userspace-source-id", self.output)

    def test_create_rejects_an_output_that_is_the_boot_image(self):
        original = self.boot.read_bytes()
        with self.assertRaisesRegex(ValueError, "must not be the boot image"):
            release_manifest.create(
                self.bundle, self.boot, self.rootfs, self.profile,
                "2" * 40, "userspace-source-id", self.boot)
        self.assertEqual(self.boot.read_bytes(), original)

    def test_create_rejects_an_output_that_aliases_the_rootfs_image(self):
        alias = self.base / "compatibility.json"
        alias.symlink_to(self.rootfs.name)
        with self.assertRaisesRegex(ValueError, "must not be the rootfs image"):
            release_manifest.create(
                self.bundle, self.boot, self.rootfs, self.profile,
                "2" * 40, "userspace-source-id", alias)
        self.assertEqual(self.rootfs.read_bytes(), b"rootfs")
        self.assertEqual(alias.read_bytes(), b"rootfs")

    def test_create_keeps_the_previous_manifest_when_the_write_fails(self):
        manifest = release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        previous = self.output.read_bytes()
        self.assertIn(manifest["rootfs"]["desktop"], previous.decode())
        with mock.patch.object(release_manifest.os, "replace",
                               side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                release_manifest.create(
                    self.bundle, self.boot, self.rootfs, self.profile,
                    "2" * 40, "userspace-source-id", self.output)
        self.assertEqual(self.output.read_bytes(), previous)
        leftovers = [path.name for path in self.base.iterdir() if path.name.startswith(".")]
        self.assertEqual(leftovers, [])

    def test_verify_rejects_a_manifest_that_points_outside_its_directory(self):
        manifest = release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        outside = self.base.parent / self.boot.name
        outside.write_bytes(self.boot.read_bytes())
        self.addCleanup(outside.unlink)
        manifest["boot"]["file"] = f"../{self.boot.name}"
        self.output.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "must be a plain name"):
            release_manifest.verify(self.output, self.bundle)

    def test_verify_rejects_a_manifest_with_duplicate_artifact_names(self):
        manifest = release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        manifest["rootfs"]["file"] = self.boot.name
        self.output.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "must have distinct names"):
            release_manifest.verify(self.output, self.bundle)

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


    def test_verify_rejects_a_symlinked_artifact(self):
        """A plain name is not enough: the link target must live in the release."""
        release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        outside = self.base.parent / f"moved-{self.base.name}-{self.boot.name}"
        outside.write_bytes(self.boot.read_bytes())
        self.addCleanup(outside.unlink)
        self.boot.unlink()
        self.boot.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "must not be a symbolic link"):
            release_manifest.verify(self.output, self.bundle)

    def test_create_rejects_a_userspace_commit_that_is_not_a_release_id(self):
        # The verifier used to accept any 40 characters, so create() recorded a
        # value that its own verify() rejected, or a non-hexadecimal identity.
        for value in ("bad", "g" * 40, "2" * 39, "2" * 41):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "40 hexadecimal"):
                    release_manifest.create(
                        self.bundle, self.boot, self.rootfs, self.profile,
                        value, "userspace-source-id", self.output)
                self.assertFalse(self.output.exists())
        manifest = release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "", "userspace-source-id", self.output)
        self.assertIsNone(manifest["rootfs"]["userspace_commit"])
        release_manifest.verify(self.output, self.bundle)

    def test_verify_rejects_a_handwritten_invalid_userspace_commit(self):
        manifest = release_manifest.create(
            self.bundle, self.boot, self.rootfs, self.profile,
            "2" * 40, "userspace-source-id", self.output)
        manifest["rootfs"]["userspace_commit"] = "g" * 40
        self.output.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "40 hexadecimal"):
            release_manifest.verify(self.output, self.bundle)

    def test_cli_reports_a_non_object_manifest_without_a_traceback(self):
        # `json.loads` accepts a list, so the schema check used to raise
        # AttributeError outside the handled exceptions and print a traceback.
        self.output.write_text("[]\n")
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools/release_manifest.py"), "verify",
             str(self.output)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("must be a JSON object", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("[PASS]", result.stdout)

if __name__ == "__main__":
    unittest.main()
