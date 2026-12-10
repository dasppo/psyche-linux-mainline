# SPDX-License-Identifier: GPL-3.0-only
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import pacman_unpack  # noqa: E402


PKGINFO = """\
pkgname = demo
pkgbase = demo
pkgver = 1.2.3-1
pkgdesc = Demonstration package
url = https://example.invalid/demo
builddate = 1700000000
packager = Builder <builder@example.invalid>
size = 4096
arch = aarch64
license = GPL-3.0-only
depend = glibc
provides = libdemo.so=1-64
"""


def build_package(path, files, compression="w:xz", install_script=None):
    with tarfile.open(path, compression) as archive:
        def add(name, payload):
            data = payload if isinstance(payload, bytes) else payload.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.startswith("usr/bin/") else 0o644
            archive.addfile(info, io.BytesIO(data))

        add(".PKGINFO", PKGINFO)
        if install_script is not None:
            add(".INSTALL", install_script)
        for name, payload in files.items():
            add(name, payload)


class Unpacking(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.rootfs = self.root / "root"
        self.rootfs.mkdir()
        self.package = self.root / "demo-1.2.3-1-aarch64.pkg.tar.xz"
        build_package(self.package, {"usr/bin/demo": "#!/bin/sh\n",
                                     "usr/lib/libdemo.so.1": b"\x7fELF"},
                      install_script="post_install() { :; }\n")

    def test_payload_is_extracted_and_metadata_is_not(self):
        installed = pacman_unpack.unpack(self.rootfs, [self.package])
        self.assertEqual(installed, ["demo"])
        self.assertTrue((self.rootfs / "usr/bin/demo").is_file())
        self.assertTrue((self.rootfs / "usr/lib/libdemo.so.1").is_file())
        self.assertFalse((self.rootfs / ".PKGINFO").exists())
        self.assertFalse((self.rootfs / ".INSTALL").exists())

    def test_the_local_database_entry_records_the_package(self):
        pacman_unpack.unpack(self.rootfs, [self.package])
        entry = self.rootfs / "var/lib/pacman/local/demo-1.2.3-1"
        desc = (entry / "desc").read_text()
        self.assertIn("%NAME%\ndemo\n", desc)
        self.assertIn("%VERSION%\n1.2.3-1\n", desc)
        self.assertIn("%DEPENDS%\nglibc\n", desc)
        # The soname is recorded without its version, which is what pacman
        # compares against a dependency on the library.
        self.assertIn("%PROVIDES%\nlibdemo.so\n", desc)
        files = (entry / "files").read_text()
        self.assertIn("usr/bin/demo\n", files)
        self.assertNotIn(".PKGINFO", files)

    def test_a_package_that_differs_from_the_plan_is_refused(self):
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({"demo": {"filename": self.package.name,
                                             "sha256": "0" * 64}}))
        with self.assertRaises(ValueError) as caught:
            pacman_unpack.unpack(self.rootfs, [self.package], plan)
        self.assertIn("differs from the database", str(caught.exception))
        self.assertFalse((self.rootfs / "usr/bin/demo").exists())

    def test_a_matching_plan_is_accepted(self):
        plan = self.root / "plan.json"
        digest = hashlib.sha256(self.package.read_bytes()).hexdigest()
        plan.write_text(json.dumps({"demo": {"filename": self.package.name,
                                             "sha256": digest}}))
        self.assertEqual(pacman_unpack.unpack(self.rootfs, [self.package], plan),
                         ["demo"])

    def test_a_package_without_metadata_is_refused(self):
        broken = self.root / "broken-1-1-aarch64.pkg.tar.xz"
        with tarfile.open(broken, "w:xz") as archive:
            data = b"payload"
            info = tarfile.TarInfo("usr/bin/broken")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        with self.assertRaises(ValueError) as caught:
            pacman_unpack.unpack(self.rootfs, [broken])
        self.assertIn("no .PKGINFO", str(caught.exception))

    @unittest.skipUnless(shutil.which("zstd"), "zstd is not installed")
    def test_a_zstd_package_is_read_through_the_cli(self):
        plain = self.root / "demo.tar"
        build_package(plain, {"usr/bin/demo": "#!/bin/sh\n"}, compression="w")
        compressed = self.root / "demo-zstd-1.2.3-1-aarch64.pkg.tar.zst"
        subprocess.run(["zstd", "-q", "-f", "-o", str(compressed), str(plain)],
                       check=True)
        installed = pacman_unpack.unpack(self.rootfs, [compressed])
        self.assertEqual(installed, ["demo"])
        self.assertTrue((self.rootfs / "usr/bin/demo").is_file())


class CommandLine(unittest.TestCase):
    def test_installed_names_are_printed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            rootfs = root / "root"
            rootfs.mkdir()
            package = root / "demo-1.2.3-1-aarch64.pkg.tar.xz"
            build_package(package, {"usr/bin/demo": "#!/bin/sh\n"})
            result = pacman_unpack.main([str(rootfs), str(package)])
            self.assertEqual(result, 0)

    def test_an_unreadable_package_fails_instead_of_half_unpacking(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            rootfs = root / "root"
            rootfs.mkdir()
            package = root / "broken.pkg.tar.xz"
            package.write_bytes(b"not a package")
            self.assertEqual(pacman_unpack.main([str(rootfs), str(package)]), 1)


if __name__ == "__main__":
    unittest.main()
