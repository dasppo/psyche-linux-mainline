# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the qcam build entry point with synthetic sources and tool stubs."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/build_qcam.sh"
QCAM = ("cam_select_dialog", "format_converter", "main", "main_window",
        "message_handler", "viewfinder_gl", "viewfinder_qt")
COMMON = ("image", "options", "ppm_writer", "stream_options")
MOC = ("cam_select_dialog", "main_window", "viewfinder_gl", "viewfinder_qt")
RESOURCES = ("assets/feathericons/feathericons.qrc", "assets/shader/shaders.qrc")
STUB = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

name, args = Path(sys.argv[0]).name, sys.argv[1:]
with open(os.environ["QCAM_TEST_LOG"], "a") as log:
    log.write(json.dumps([name, args]) + "\n")
qt = os.environ.get("QCAM_TEST_QT", "6.11.1")
if name == "pkg-config":
    option = args[0]
    if option == "--exact-version=0.7.1":
        sys.exit(os.environ.get("QCAM_TEST_LIBCAMERA", "0.7.1") != "0.7.1")
    if option.startswith("--exact-version="):
        sys.exit(option.split("=", 1)[1] != qt)
    if option == "--atleast-version=6.2":
        sys.exit(tuple(map(int, qt.split("."))) < (6, 2))
    if option == "--exists":
        sys.exit(os.environ.get("QCAM_TEST_TIFF") != "1")
    if option == "--modversion":
        print("4.7.1" if args[1] == "libtiff-4" else qt)
    elif option == "--variable=libexecdir":
        print(os.environ["QCAM_TEST_QT_LIBEXEC"])
    elif option == "--cflags":
        if os.environ.get("QCAM_TEST_FAIL_FLAGS"):
            sys.exit(1)
        print("-I/usr/include/synthetic -DQT_CORE_LIB -pthread")
    elif option == "--libs":
        print("-lcamera -lcamera-base -lQt6Widgets" +
              (" -ltiff" if "libtiff-4" in args else ""))
    else:
        raise SystemExit("Unexpected pkg-config operation")
elif name in ("moc", "rcc") and args == ["-v"]:
    print(name, os.environ.get("QCAM_TEST_TOOL_QT", qt))
elif name == "c++" and args == ["-dumpfullversion", "-dumpversion"]:
    print("15.2.0")
elif name == "c++" and args == ["-dumpmachine"]:
    print("aarch64-linux-musl")
elif name in ("moc", "rcc", "c++") and "-o" in args:
    if os.environ.get("QCAM_TEST_FAIL_TOOL") == name:
        sys.exit(1)
    output = Path(args[args.index("-o") + 1])
    output.write_bytes(b"synthetic executable\n" if name == "c++" else b"// generated fixture\n")
    output.chmod(0o755 if name == "c++" else 0o644)
else:
    raise SystemExit("Unexpected tool invocation")
'''


class QcamBuild(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source tree"
        self.output = self.root / "qcam output"
        self.log = self.root / "commands.jsonl"
        self.bin = self.root / "bin"
        self.qt_tools = self.root / "qt tools"
        self.bin.mkdir()
        self.qt_tools.mkdir()
        self.source.mkdir()
        (self.source / "meson.build").write_text("project('libcamera', 'cpp',\n    version : '0.7.1',\n)\n")
        for directory, names in (("qcam", QCAM), ("common", (*COMMON, "dng_writer"))):
            parent = self.source / "src/apps" / directory
            parent.mkdir(parents=True)
            for name in names:
                (parent / f"{name}.cpp").write_text("// synthetic source\n")
                (parent / f"{name}.h").write_text("// synthetic header\n")
        for name in RESOURCES:
            path = self.source / "src/apps/qcam" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("<RCC/>\n")
        for tool in (self.bin / "c++", self.bin / "pkg-config",
                     self.qt_tools / "moc", self.qt_tools / "rcc"):
            tool.write_text(STUB)
            tool.chmod(0o755)
        self.environment = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                            "CXX": str(self.bin / "c++"),
                            "QCAM_TEST_LOG": str(self.log),
                            "QCAM_TEST_QT_LIBEXEC": str(self.qt_tools)}

    def run_build(self, **environment):
        return subprocess.run(["bash", str(SCRIPT), str(self.source), str(self.output)],
                              env={**self.environment, **environment}, text=True, capture_output=True)

    def calls(self, tool):
        if not self.log.exists():
            return []
        return [args for name, args in map(json.loads, self.log.read_text().splitlines())
                if name == tool]

    def test_build_uses_only_application_sources_and_preserves_the_input_tree(self):
        before = {str(path): path.read_bytes() for path in self.source.rglob("*") if path.is_file()}
        result = self.run_build()
        self.assertEqual(result.returncode, 0, result.stderr)
        compile_call = next(args for args in self.calls("c++") if "-o" in args)
        expected = ([f"{name}.cpp" for name in (*QCAM, *COMMON)] +
                    [f"moc_{name}.cpp" for name in MOC] +
                    ["qrc_feathericons.cpp", "qrc_shaders.cpp"])
        self.assertCountEqual([Path(arg).name for arg in compile_call if arg.endswith(".cpp")], expected)
        self.assertIn("-std=c++20", compile_call)
        self.assertIn("-DQT_NO_KEYWORDS", compile_call)
        self.assertIn(f"-ffile-prefix-map={self.source}=libcamera", compile_call)
        self.assertGreater(compile_call.index("-lcamera"), compile_call.index("-o"))
        self.assertEqual(len([args for args in self.calls("moc") if "-o" in args]), 4)
        self.assertEqual(len([args for args in self.calls("rcc") if "-o" in args]), 2)
        for args in self.calls("moc"):
            if "-o" in args:
                self.assertIn("-DQT_CORE_LIB", args)
                self.assertIn("-DQT_NO_KEYWORDS", args)
                self.assertNotIn("-pthread", args)
        self.assertEqual({str(path): path.read_bytes() for path in self.source.rglob("*")
                          if path.is_file()}, before)
        self.assertEqual(sorted(path.name for path in self.output.iterdir()),
                         ["build-metadata.json", "qcam"])
        metadata = json.loads((self.output / "build-metadata.json").read_text())
        self.assertIsNone(metadata["tiff_version"])
        self.assertEqual(metadata["libcamera_version"], "0.7.1")
        self.assertEqual(metadata["qcam_sha256"],
                         hashlib.sha256((self.output / "qcam").read_bytes()).hexdigest())
        self.assertNotIn(str(self.root), json.dumps(metadata))

    def test_tiff_adds_its_define_source_and_link_dependency_together(self):
        result = self.run_build(QCAM_TEST_TIFF="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        compile_call = next(args for args in self.calls("c++") if "-o" in args)
        self.assertIn("-DHAVE_TIFF", compile_call)
        self.assertIn(str(self.source / "src/apps/common/dng_writer.cpp"), compile_call)
        self.assertIn("-ltiff", compile_call)
        metadata = json.loads((self.output / "build-metadata.json").read_text())
        self.assertEqual(metadata["tiff_version"], "4.7.1")

    def test_existing_output_is_rejected_without_overwriting_files(self):
        self.output.mkdir()
        sentinel = self.output / "keep"
        sentinel.write_text("keep\n")
        self.assertNotEqual(self.run_build().returncode, 0)
        self.assertEqual(sentinel.read_text(), "keep\n")
        self.assertEqual(self.calls("c++"), [])

    def test_symlink_output_is_rejected(self):
        self.output.symlink_to(self.root / "absent")
        self.assertNotEqual(self.run_build().returncode, 0)
        self.assertTrue(self.output.is_symlink())

    def test_wrong_source_or_missing_application_input_is_rejected(self):
        for relative, replacement in (("meson.build", "version : '0.8.0',\n"),
                                      ("src/apps/qcam/main.cpp", None)):
            with self.subTest(input=relative):
                path = self.source / relative
                original = path.read_bytes()
                if replacement is None:
                    path.unlink()
                else:
                    path.write_text(replacement)
                self.assertNotEqual(self.run_build().returncode, 0)
                self.assertFalse(self.output.exists())
                path.write_bytes(original)

    def test_dependency_and_tool_version_errors_abort_before_output_creation(self):
        for environment in ({"QCAM_TEST_LIBCAMERA": "0.8.0"}, {"QCAM_TEST_QT": "6.1.0"},
                            {"QCAM_TEST_TOOL_QT": "5.15.2"}, {"QCAM_TEST_FAIL_FLAGS": "1"}):
            with self.subTest(environment=environment):
                self.assertNotEqual(self.run_build(**environment).returncode, 0)
                self.assertFalse(self.output.exists())
        (self.qt_tools / "moc").unlink()
        self.assertNotEqual(self.run_build().returncode, 0)
        self.assertFalse(self.output.exists())

    def test_generation_or_link_failure_leaves_no_artifact(self):
        for tool in ("moc", "rcc", "c++"):
            with self.subTest(tool=tool):
                self.assertNotEqual(self.run_build(QCAM_TEST_FAIL_TOOL=tool).returncode, 0)
                self.assertEqual(list(self.output.iterdir()), [])
                self.output.rmdir()

    def test_workflow_is_manual_clean_main_native_and_verifies_the_source(self):
        workflow = (ROOT / ".github/workflows/qcam.yml").read_text()
        self.assertIn("on:\n  workflow_dispatch:\n\n", workflow)
        self.assertIn("github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'", workflow)
        self.assertIn("runs-on: ubuntu-24.04-arm", workflow)
        self.assertIn("alpine:3.24 sh -eu", workflow)
        self.assertIn("git status --porcelain --untracked-files=all", workflow)
        self.assertIn('test "$(git rev-parse HEAD)" = "$GITHUB_SHA"', workflow)
        self.assertIn("libcamera-dev=0.7.1-r1 qt6-qtbase-dev", workflow)
        self.assertIn("0904342980cb228a7f930ddee813de9f6196bca38a15670e0fb6072a0d143f1d", workflow)
        self.assertLess(workflow.index("sha256sum -c -"), workflow.index("tar -xzf"))
        self.assertIn("patch --batch --forward --fuzz=0", workflow)
        self.assertIn("nura_pmaports/patches/libcamera/qcam-screen-orientation.patch", workflow)
        uploads = workflow.split("          path: |\n", 1)[1].split("          if-no-files-found:", 1)[0]
        self.assertEqual([line.strip().rsplit("/", 1)[-1] for line in uploads.splitlines()],
                         ["qcam", "build-metadata.json"])


if __name__ == "__main__":
    unittest.main()
