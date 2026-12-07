# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the patched libcamera overlay build script and workflow."""

import hashlib
import json
import os
from pathlib import Path
from shutil import which
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/build_libcamera.sh"
PATCH = ROOT / "nura_pmaports/patches/libcamera/imx766-sensor-helper.patch"

STUB = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

name, args = Path(sys.argv[0]).name, sys.argv[1:]
with open(os.environ["LIBCAMERA_TEST_LOG"], "a") as log:
    log.write(json.dumps([name, args]) + "\n")
if name == "c++":
    if args == ["-dumpfullversion", "-dumpversion"]:
        print("15.2.0")
    elif args == ["-dumpmachine"]:
        print("aarch64-linux-musl")
    else:
        raise SystemExit(f"Unexpected c++ args: {args}")
elif name == "meson":
    cmd = args[0]
    if cmd == "setup":
        build_dir = Path(args[1])
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "ipa-priv-key.pem").write_text("synthetic-key\n")
    elif cmd == "compile":
        pass
    elif cmd == "install":
        destdir = Path(os.environ["DESTDIR"])
        bad = os.environ.get("LIBCAMERA_TEST_BAD_PAYLOAD", "")
        header = b"\x7fELF\x02\x01\x01" + b"\x00" * 11 + b"\xb7\x00"
        for rel in (
            "usr/lib/libcamera.so.0.7.1",
            "usr/lib/libcamera-base.so.0.7.1",
            "usr/lib/libcamera/ipa/ipa_soft_simple.so",
            "usr/bin/qcam",
            "usr/bin/cam",
            "usr/lib/gstreamer-1.0/libgstlibcamera.so",
            "usr/libexec/libcamera/v4l2-compat.so",
        ):
            target = destdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"a saved page, not an object\n" if rel == bad
                               else header + b"synthetic:" + rel.encode())
            target.chmod(0o755)
    else:
        raise SystemExit(f"Unexpected meson cmd: {cmd}")
elif name == "strip":
    path = Path(args[0])
    path.write_bytes(path.read_bytes() + b":stripped")
elif name in ("pkg-config",):
    pass
else:
    raise SystemExit(f"Unexpected tool: {name}")
'''


class LibcameraBuildTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "libcamera-src"
        self.output = self.root / "libcamera-out"
        self.log = self.root / "commands.jsonl"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.source.mkdir()
        (self.source / "meson.build").write_text("project('libcamera', 'cpp',\n    version : '0.7.1',\n)\n")
        for rel in (
            "src/ipa/libipa/camera_sensor_helper.cpp",
            "src/ipa/simple/soft_simple.cpp",
            "src/libcamera/sensor/camera_sensor_properties.cpp",
        ):
            p = self.source / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("// synthetic\n")
        sign_script = self.source / "src/ipa/ipa-sign.sh"
        sign_script.parent.mkdir(parents=True, exist_ok=True)
        sign_script.write_text("#!/bin/sh\nprintf 'sig:%s' \"$2\" > \"$3\"\n")
        for tool in ("c++", "meson", "strip", "pkg-config"):
            t = self.bin / tool
            t.write_text(STUB)
            t.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "CXX": str(self.bin / "c++"),
            "STRIP": str(self.bin / "strip"),
            "LIBCAMERA_TEST_LOG": str(self.log),
        }

    def test_imx766_patch_defines_14bit_gain_and_black_level(self):
        patch = PATCH.read_text()
        self.assertIn('REGISTER_CAMERA_SENSOR_HELPER("imx766", CameraSensorHelperImx766)', patch)
        self.assertIn("blackLevel_ = 4096;", patch)
        self.assertIn("AnalogueGainLinear{ 0, 16384, -1, 16384 }", patch)
        self.assertIn('"imx766"', patch)
        self.assertIn("againMinStep", patch)

    def test_build_stages_stripped_overlay_and_resigned_ipa(self):
        res = subprocess.run(
            ["bash", str(SCRIPT), str(self.source), str(self.output)],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        overlay = self.output / "rootfs-overlay"
        ipa = overlay / "usr/lib/libcamera/ipa/ipa_soft_simple.so"
        sig = overlay / "usr/lib/libcamera/ipa/ipa_soft_simple.so.sign"
        self.assertTrue(ipa.read_bytes().endswith(b":stripped"))
        self.assertTrue(sig.read_text().startswith("sig:"))
        metadata = json.loads((self.output / "build-metadata.json").read_text())
        self.assertEqual(metadata["application"], "libcamera")
        self.assertEqual(metadata["libcamera_version"], "0.7.1")
        self.assertEqual(
            metadata["files"]["usr/lib/libcamera.so.0.7.1"],
            hashlib.sha256((overlay / "usr/lib/libcamera.so.0.7.1").read_bytes()).hexdigest(),
        )

    def test_failed_staged_listing_aborts_the_build(self):
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "find").write_text("#!/bin/sh\nexit 1\n")
        (stub / "find").chmod(0o755)
        res = subprocess.run(
            ["bash", str(SCRIPT), str(self.source), str(self.output)],
            env={**self.env, "PATH": f"{stub}:{self.env['PATH']}"},
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Cannot list the staged tree", res.stderr)

    def test_staged_payload_that_is_not_an_object_aborts_the_build(self):
        res = subprocess.run(
            ["bash", str(SCRIPT), str(self.source), str(self.output)],
            env={**self.env, "LIBCAMERA_TEST_BAD_PAYLOAD": "usr/bin/qcam"},
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Staged runtime file is not an AArch64 ELF: usr/bin/qcam", res.stderr)
        self.assertFalse((self.output / "rootfs-overlay/usr/bin/qcam").exists())

    def test_missing_signing_tool_aborts_before_compilation(self):
        isolated = self.root / "without-signing-tool"
        isolated.mkdir()
        for tool in ("dirname", "basename", "grep", "python3"):
            (isolated / tool).symlink_to(which(tool))
        for tool in ("c++", "meson", "strip", "pkg-config"):
            (isolated / tool).symlink_to(self.bin / tool)
        result = subprocess.run(
            [which("bash"), str(SCRIPT), str(self.source), str(self.output)],
            env={**self.env, "PATH": str(isolated)}, capture_output=True, text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Required build tool is missing: openssl", result.stderr)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.log.exists())

    def test_workflow_is_manual_clean_main_native(self):
        workflow = (ROOT / ".github/workflows/libcamera.yml").read_text()
        self.assertIn("on:\n  workflow_dispatch:\n\n", workflow)
        self.assertIn("github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'", workflow)
        self.assertIn("runs-on: ubuntu-24.04-arm", workflow)
        self.assertIn("nura_pmaports/patches/libcamera/qcam-screen-orientation.patch", workflow)
        self.assertIn("nura_pmaports/patches/libcamera/imx766-sensor-helper.patch", workflow)
        self.assertIn("bash /work/tools/build_libcamera.sh", workflow)
        packages = workflow.split("apk add --no-cache", 1)[1].split("export SOURCE_URL", 1)[0]
        self.assertIn("openssl", packages.split())


if __name__ == "__main__":
    unittest.main()
