#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Offline .deb resolution: the pool decides, not the host's package state."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import deb_closure  # noqa: E402


INDEX = """\
Package: systemd
Version: 255.4-1ubuntu8
Architecture: arm64
Filename: pool/main/s/systemd/systemd_255.4-1ubuntu8_arm64.deb
Depends: libc6 (>= 2.39), libsystemd-shared (= 255.4-1ubuntu8)
Pre-Depends: libcap2

Package: libsystemd-shared
Version: 255.4-1ubuntu8
Architecture: arm64
Filename: pool/main/s/systemd/libsystemd-shared_255.4-1ubuntu8_arm64.deb
Depends: libc6 (>= 2.39)

Package: libcap2
Version: 1:2.66-5ubuntu2
Architecture: arm64
Filename: pool/main/libc/libcap2/libcap2_2.66-5ubuntu2_arm64.deb
Depends: libc6 (>= 2.39)

Package: libc6
Version: 2.39-0ubuntu8
Architecture: arm64
Filename: pool/main/g/glibc/libc6_2.39-0ubuntu8_arm64.deb

Package: iproute2
Version: 6.1.0-1
Architecture: arm64
Filename: pool/main/i/iproute2/iproute2_6.1.0-1_arm64.deb
Depends: libc6, libmnl0 | libcap2

Package: foreign-tool
Version: 1.0
Architecture: amd64
Filename: pool/main/f/foreign-tool/foreign-tool_1.0_amd64.deb
"""

STATUS = """\
Package: libc6
Status: install ok installed
Version: 2.39-0ubuntu8
Architecture: arm64

Package: base-files
Status: install ok installed
Version: 13ubuntu10
Architecture: arm64
"""


class ClosureTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.work))
        self.pool = self.work / "pool"
        self.pool.mkdir()
        self.index = self.work / "Packages"
        self.index.write_text(INDEX)
        self.status = self.work / "status"
        self.status.write_text(STATUS)
        # A pool holds the archive under the file name the index advertises, so
        # the fixture has to use those names rather than bare package names.
        for name in ("systemd", "libsystemd-shared", "libcap2", "iproute2"):
            (self.pool / self._deb_name(name)).write_bytes(b"!<arch>\n")

    @staticmethod
    def _deb_name(name):
        for stanza in INDEX.split("\n\n"):
            fields = dict(line.split(": ", 1) for line in stanza.splitlines()
                          if ": " in line)
            if fields.get("Package") == name:
                return Path(fields["Filename"]).name
        raise AssertionError(name)

    def test_index_parsing_keeps_stanzas(self):
        packages = deb_closure.parse_index(INDEX)
        self.assertEqual(sorted(packages), ["foreign-tool", "iproute2", "libc6",
                                            "libcap2", "libsystemd-shared", "systemd"])
        self.assertEqual(packages["systemd"][0]["Architecture"], "arm64")

    def test_gzip_index_is_detected_by_magic(self):
        import gzip
        packed = self.work / "Packages.gz"
        packed.write_bytes(gzip.compress(INDEX.encode()))
        self.assertEqual(deb_closure.parse_index(deb_closure._open_text(packed)),
                         deb_closure.parse_index(INDEX))

    def test_relations_split_alternatives(self):
        self.assertEqual(deb_closure.parse_relations("a (>= 1), b:any | c [arm64]"),
                         [["a"], ["b", "c"]])

    def test_installed_set_skips_closure_members(self):
        installed = deb_closure.installed_packages(self.status)
        self.assertEqual(sorted(installed), ["base-files", "libc6"])
        files, plan = deb_closure.resolve(
            deb_closure.parse_index(INDEX), installed, ["systemd"], "arm64", self.pool)
        # libc6 is installed, so only the three absent packages are selected.
        self.assertEqual([Path(path).name for path in files],
                         [self._deb_name("libcap2"), self._deb_name("libsystemd-shared"),
                          self._deb_name("systemd")])
        self.assertEqual(plan["libcap2"]["reason"], "systemd")

    def test_alternative_picks_installed_then_pool_member(self):
        installed = deb_closure.installed_packages(self.status)
        _, plan = deb_closure.resolve(deb_closure.parse_index(INDEX), installed,
                                      ["iproute2"], "arm64", self.pool)
        # libc6 is installed; the second group prefers the installed libc6? no --
        # libmnl0 is absent and libcap2 is in the pool, so libcap2 is chosen.
        self.assertEqual(sorted(plan), ["iproute2", "libcap2"])

    def test_architecture_filter_rejects_a_foreign_package(self):
        with self.assertRaises(deb_closure.ResolutionError) as raised:
            deb_closure.resolve(deb_closure.parse_index(INDEX), {},
                                ["foreign-tool"], "arm64", self.pool)
        self.assertIn("neither installed", str(raised.exception))

    def test_missing_dependency_names_the_dependent(self):
        text = INDEX.replace("Package: libcap2", "Package: libcap2-renamed")
        with self.assertRaises(deb_closure.ResolutionError) as raised:
            deb_closure.resolve(deb_closure.parse_index(text), {},
                                ["systemd"], "arm64", self.pool)
        self.assertIn("libcap2", str(raised.exception))
        self.assertIn("systemd", str(raised.exception))

    def test_missing_pool_file_is_an_error(self):
        (self.pool / self._deb_name("libcap2")).unlink()
        with self.assertRaises(deb_closure.ResolutionError) as raised:
            deb_closure.resolve(deb_closure.parse_index(INDEX), {},
                                ["systemd"], "arm64", self.pool)
        self.assertIn("is not in the pool", str(raised.exception))

    def test_status_without_dpkg_database_is_an_error(self):
        with self.assertRaises(deb_closure.ResolutionError):
            deb_closure.installed_packages(self.work / "absent")

    def test_cycle_terminates(self):
        text = ("Package: a\nArchitecture: arm64\nFilename: pool/a.deb\nDepends: b\n\n"
                "Package: b\nArchitecture: arm64\nFilename: pool/b.deb\nDepends: a\n")
        for name in ("a", "b"):
            (self.pool / f"{name}.deb").write_bytes(b"!<arch>\n")
        # The synthetic index advertises pool/a.deb and pool/b.deb.
        files, plan = deb_closure.resolve(deb_closure.parse_index(text), {},
                                          ["a"], "arm64", self.pool)
        self.assertEqual([Path(path).name for path in files], ["a.deb", "b.deb"])

    def test_plan_records_the_requested_package(self):
        _, plan = deb_closure.resolve(deb_closure.parse_index(INDEX),
                                      deb_closure.installed_packages(self.status),
                                      ["systemd"], "arm64", self.pool)
        self.assertEqual(plan["systemd"]["reason"], "requested")


if __name__ == "__main__":
    unittest.main()
