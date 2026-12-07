# SPDX-License-Identifier: GPL-3.0-only
"""The initramfs must stage the loader and libraries of every shipped executable.

The builder runs the real closure over an AArch64 sysroot, so these tests run
the same shell block against host binaries by translating the architecture
names. That exercises the seed, the transitive walk and the staged-tree
verification instead of only matching source text.
"""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
BUILD = (ROOT / "tools/build_mainline_initramfs.sh").read_text()
START = "needed() {"
END = 'install -m 0755 "$root/kernel/initramfs/init"'
SNIPPET = BUILD.split(START, 1)[1].split(END, 1)[0]
HOST_LIB = next((Path(p) for p in ("/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu")
                 if Path(p, "libc.so.6").exists()), None)
HOST_LOADER = next((path for path in (Path("/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2"),
                                      Path("/usr/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2"))
                    if path.is_file()), None)
SYSROOT_LOADER = "lib64/ld-linux-x86-64.so.2"
LOADER_MARKER = b"\n# staged from the sysroot\n"


@unittest.skipUnless(HOST_LIB and HOST_LOADER and shutil.which("readelf"),
                     "host readelf, libc and loader are required")
class StagedDependencies(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.staging = self.root / "root"
        for directory in ("bin", "sbin", "usr/lib/x86_64-linux-gnu", "work"):
            (self.staging / directory).mkdir(parents=True, exist_ok=True)
        shutil.copy2("/bin/true", self.staging / "bin/busybox")
        shutil.copy2("/bin/ls", self.staging / "sbin/dropbear")
        (self.staging / "lib64").symlink_to("usr/lib/x86_64-linux-gnu")
        # The builder now stages the loader from the path the binaries resolve
        # rather than from the library directory, so the sysroot needs the
        # interpreter path to exist. The marker keeps the two sources apart.
        self.sysroot = self.root / "sysroot"
        (self.sysroot / "lib64").mkdir(parents=True)
        (self.sysroot / SYSROOT_LOADER).write_bytes(HOST_LOADER.read_bytes() + LOADER_MARKER)

    def run_block(self, gnu_lib=None):
        body = ("needed() {" + SNIPPET
                .replace("aarch64-linux-gnu", "x86_64-linux-gnu")
                .replace("ld-linux-aarch64.so.1", "ld-linux-x86-64.so.2"))
        script = self.root / "block.sh"
        script.write_text(
            "set -euo pipefail\n"
            f"staging={self.staging}\n"
            f"sys={self.sysroot}\n"
            f"gnu_lib={gnu_lib or HOST_LIB}\n"
            f'work={self.staging / "work"}\n'
            + body
        )
        return subprocess.run(["/bin/bash", str(script)], capture_output=True, text=True,
                              timeout=120)

    def test_loader_and_needed_libraries_of_both_executables_are_staged(self):
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        libraries = self.staging / "usr/lib/x86_64-linux-gnu"
        self.assertTrue((libraries / "libc.so.6").is_file())
        staged = libraries / "ld-linux-x86-64.so.2"
        self.assertTrue(staged.is_file())
        self.assertTrue(staged.read_bytes().endswith(LOADER_MARKER),
                        "the loader was not staged from the sysroot interpreter path")

    def test_sysroot_without_the_requested_loader_is_rejected(self):
        (self.sysroot / SYSROOT_LOADER).unlink()
        result = self.run_block()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("has no /lib64/ld-linux-x86-64.so.2 to stage", result.stderr)

    def test_loader_that_resolves_outside_the_sysroot_is_rejected(self):
        (self.sysroot / SYSROOT_LOADER).unlink()
        (self.sysroot / SYSROOT_LOADER).symlink_to("/bin/true")
        result = self.run_block()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("which is outside", result.stderr)

    def test_executables_must_agree_on_the_interpreter(self):
        binary = self.staging / "sbin/dropbear"
        patched = binary.read_bytes().replace(b"/lib64/ld-linux-x86-64.so.2",
                                             b"/lib32/ld-linux-x86-64.so.2")
        binary.write_bytes(patched)
        result = self.run_block()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("asks for ELF interpreter /lib32/ld-linux-x86-64.so.2", result.stderr)

    def test_loader_path_missing_from_the_staging_tree_is_rejected(self):
        (self.staging / "lib64").unlink()
        result = self.run_block()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not resolve to", result.stderr)

    def fake_sysroot(self):
        library = self.root / "fake-lib"
        library.mkdir()
        needed = set()
        for binary in ("/bin/true", "/bin/ls"):
            listing = subprocess.run(["readelf", "-d", binary], capture_output=True,
                                     text=True, check=True).stdout
            needed |= set(re.findall(r"\(NEEDED\)\s+Shared library: \[(.+?)\]", listing))
        for name in needed | {"ld-linux-x86-64.so.2", "libnss_files.so.2"}:
            shutil.copy2(HOST_LIB / name, library / name)
        return library

    def test_library_for_another_architecture_is_rejected(self):
        library = self.fake_sysroot()
        patched = bytearray((library / "libc.so.6").read_bytes())
        patched[18:20] = (0xB7).to_bytes(2, "little")
        (library / "libc.so.6").write_bytes(bytes(patched))
        result = self.run_block(gnu_lib=library)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("libc.so.6 is built for AArch64", result.stderr)

    def test_missing_sysroot_library_is_rejected(self):
        empty = self.root / "empty-sysroot"
        empty.mkdir()
        result = self.run_block(gnu_lib=empty)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No such file", result.stderr)


if __name__ == "__main__":
    unittest.main()
