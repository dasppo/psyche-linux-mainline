# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the libcamera overlay checks used by the rootfs build and audit."""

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
