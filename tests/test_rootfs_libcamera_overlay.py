# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the libcamera overlay checks used by the rootfs build and audit."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "tools/build_mainline_rootfs.sh"
sys.path.insert(0, str(ROOT / "tools"))
import audit_mainline_rootfs as audit


AARCH64_ELF = b"\x7fELF\x02\x01\x01" + b"\x00" * 11 + b"\xb7\x00" + b"\x00" * 40
X86_64_ELF = b"\x7fELF\x02\x01\x01" + b"\x00" * 11 + b"\x3e\x00" + b"\x00" * 40
OVERLAY_FILES = {
    "usr/lib/libcamera.so.0.7.1",
    "usr/lib/libcamera-base.so.0.7.1",
    "usr/lib/libcamera/ipa/ipa_soft_simple.so",
    "usr/lib/libcamera/ipa/ipa_soft_simple.so.sign",
    "usr/bin/qcam",
}


def overlay_snippet():
    """Return the overlay validation program embedded in the build script."""
    text = BUILD.read_text()
    marker = "<<'PYLIBCAM'\n"
    start = text.index(marker) + len(marker)
    return text[start:text.index("\nPYLIBCAM\n", start) + 1]


def copy_snippet():
    """Return the overlay copy loop embedded in the rootfs build script."""
    text = BUILD.read_text()
    start = text.index("if [[ -n $libcamera_overlay ]]; then\n    # Drop stock IPA modules")
    return text[start:text.index("\nfi\n", start) + len("\nfi\n")]


class LibcameraOverlayCopy(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.overlay = self.root / "overlay"
        self.rootfs = self.root / "rootfs"
        ipa = self.rootfs / "usr/lib/libcamera/ipa"
        ipa.mkdir(parents=True)
        (ipa / "ipa_stock.so").write_bytes(b"stock")
        (ipa / "ipa_other.so.sign").write_bytes(b"stock-signature")
        self.files = {
            "usr/lib/libcamera.so.0.7.1": AARCH64_ELF,
            "usr/lib/libcamera/ipa/ipa_soft_simple.so": AARCH64_ELF,
            "usr/lib/libcamera/ipa/ipa_soft_simple.so.sign": b"signature\n",
        }
        for rel, content in self.files.items():
            path = self.overlay / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def run_copy(self, path=None):
        self.work = self.root / "work"
        self.work.mkdir(exist_ok=True)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir(exist_ok=True)
        script = self.root / "copy.sh"
        # Model the builder's own trap: $work is deleted however the script exits.
        script.write_text('work="' + str(self.work) + '"\ntrap \'rm -rf -- "$work"\' EXIT\n'
                          + copy_snippet())
        environment = {**os.environ, "libcamera_overlay": str(self.overlay),
                       "rootfs": str(self.rootfs), "TMPDIR": str(self.scratch),
                       "PATH": path or os.environ["PATH"]}
        return subprocess.run(["bash", "-euo", "pipefail", str(script)],
                              env=environment, capture_output=True, text=True, check=False)

    def test_copies_overlay_files_with_signature_permissions(self):
        result = self.run_copy()
        self.assertEqual(result.returncode, 0, result.stderr)
        for rel, content in self.files.items():
            staged = self.rootfs / rel
            self.assertEqual(staged.read_bytes(), content)
        self.assertEqual((self.rootfs / "usr/lib/libcamera.so.0.7.1").stat().st_mode & 0o777, 0o755)
        self.assertEqual(
            (self.rootfs / "usr/lib/libcamera/ipa/ipa_soft_simple.so.sign").stat().st_mode & 0o777,
            0o644)
        self.assertFalse((self.rootfs / "usr/lib/libcamera/ipa/ipa_stock.so").exists())

    def test_failed_copy_leaves_no_listing_behind(self):
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "install").write_text("#!/bin/sh\nexit 1\n")
        (stub / "install").chmod(0o755)
        result = self.run_copy(path=f"{stub}:{os.environ['PATH']}")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.work.exists())
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_failed_overlay_listing_aborts_instead_of_installing_nothing(self):
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "find").write_text("#!/bin/sh\nexit 1\n")
        (stub / "find").chmod(0o755)
        result = self.run_copy(path=f"{stub}:{os.environ['PATH']}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot list the libcamera overlay", result.stderr)
        self.assertFalse((self.rootfs / "usr/lib/libcamera.so.0.7.1").exists())


class LibcameraOverlaySnippet(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.overlay = self.root / "overlay"
        for rel in sorted(OVERLAY_FILES):
            path = self.overlay / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic-signature\n" if rel.endswith(".sign") else AARCH64_ELF)

    def run_snippet(self):
        script = self.root / "overlay_check.py"
        script.write_text(overlay_snippet())
        return subprocess.run([sys.executable, str(script), str(self.overlay)],
                              capture_output=True, text=True, check=False)

    def test_complete_aarch64_overlay_is_accepted(self):
        result = self.run_snippet()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_symlinked_ipa_directory_is_rejected(self):
        ipa = self.overlay / "usr/lib/libcamera/ipa"
        outside = self.root / "outside-ipa"
        outside.mkdir()
        (outside / "ipa_soft_simple.so").write_bytes(AARCH64_ELF)
        for entry in sorted(ipa.iterdir()):
            entry.unlink()
        ipa.rmdir()
        ipa.symlink_to(outside)
        result = self.run_snippet()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("contains symlink", result.stderr)

    def test_symlinked_overlay_file_is_rejected(self):
        target = self.overlay / "usr/bin/qcam"
        outside = self.root / "qcam"
        outside.write_bytes(AARCH64_ELF)
        target.unlink()
        target.symlink_to(outside)
        result = self.run_snippet()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("contains symlink", result.stderr)

    def test_plain_text_payload_is_rejected(self):
        (self.overlay / "usr/lib/libcamera-base.so.0.7.1").write_bytes(b"# not an object\n")
        result = self.run_snippet()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not AArch64", result.stderr)

    def test_plain_text_executable_is_rejected(self):
        (self.overlay / "usr/bin/qcam").write_bytes(b"a shell wrapper, not the binary\n")
        result = self.run_snippet()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not AArch64", result.stderr)

    def test_empty_signature_is_rejected(self):
        (self.overlay / "usr/lib/libcamera/ipa/ipa_soft_simple.so.sign").write_bytes(b"")
        result = self.run_snippet()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("signature is empty", result.stderr)

    def test_non_aarch64_elf_is_rejected(self):
        (self.overlay / "usr/lib/libcamera/ipa/ipa_soft_simple.so").write_bytes(X86_64_ELF)
        result = self.run_snippet()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not AArch64", result.stderr)


class LibcameraOverlayAuditHelpers(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.overlay = self.root / "overlay"
        for rel in sorted(OVERLAY_FILES):
            path = self.overlay / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(AARCH64_ELF)

    def test_helper_returns_regular_files(self):
        files = audit.libcamera_overlay_files(self.overlay)
        self.assertEqual({"/" + p.relative_to(self.overlay).as_posix() for p in files},
                         {"/" + rel for rel in OVERLAY_FILES})

    def test_helper_rejects_symlinked_directory(self):
        ipa = self.overlay / "usr/lib/libcamera/ipa"
        outside = self.root / "outside-ipa"
        outside.mkdir()
        (outside / "ipa_soft_simple.so").write_bytes(AARCH64_ELF)
        (ipa / "ipa_soft_simple.so").unlink()
        (ipa / "ipa_soft_simple.so.sign").unlink()
        ipa.rmdir()
        ipa.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "symlink"):
            audit.libcamera_overlay_files(self.overlay)

    def test_helper_rejects_symlinked_file(self):
        target = self.overlay / "usr/lib/libcamera.so.0.7.1"
        outside = self.root / "libcamera.so"
        outside.write_bytes(AARCH64_ELF)
        target.unlink()
        target.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "symlink"):
            audit.libcamera_overlay_files(self.overlay)

    def test_helper_rejects_missing_usr_directory(self):
        with self.assertRaisesRegex(ValueError, "missing libcamera overlay usr"):
            audit.libcamera_overlay_files(self.root / "absent")

    def test_empty_ipa_expectation_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "ipa_soft_simple"):
            audit.require_libcamera_ipas(set())
        audit.require_libcamera_ipas({"ipa_soft_simple.so"})


if __name__ == "__main__":
    unittest.main()
