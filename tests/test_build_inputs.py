#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""The offline input record an image is reproducible from, without an image."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import build_inputs  # noqa: E402


class BuildInputs(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def write(self, name, content=b"data"):
        path = self.base / name
        path.write_bytes(content)
        return path

    def test_a_record_names_every_input_by_role_and_hash(self):
        base = self.write("ArchLinuxARM-aarch64-latest.tar.gz", b"base")
        database = self.write("core.db", b"core")
        records = build_inputs.parse_inputs([f"base={base}", f"database={database}"])
        document = build_inputs.snapshot("pacman", "arch", records)
        self.assertEqual(document["schema"], build_inputs.SCHEMA)
        self.assertEqual(document["family"], "pacman")
        self.assertEqual([item["role"] for item in document["inputs"]],
                         ["base", "database"])
        self.assertEqual(document["inputs"][0]["sha256"], build_inputs.digest(base))
        self.assertEqual(document["inputs"][0]["bytes"], 4)

    def test_the_same_file_in_two_caches_is_one_input(self):
        # An extra package cache can hold a copy of the same signed index.
        first = self.write("APKINDEX.3cace40b.tar.gz", b"index")
        second = self.base / "extra"
        second.mkdir()
        copy = second / first.name
        copy.write_bytes(b"index")
        document = build_inputs.snapshot("alpine", "alpine",
                                         build_inputs.parse_inputs(
                                             [f"index={first}", f"index={copy}"]))
        self.assertEqual(len(document["inputs"]), 1)

    def test_two_snapshots_of_one_index_name_are_both_recorded(self):
        # An APKINDEX keeps its name as long as the signing key does, so two
        # caches can supply different snapshots of it; the hash tells them apart.
        first = self.write("APKINDEX.3cace40b.tar.gz", b"older")
        second = self.base / "other"
        second.mkdir()
        snapshot = second / first.name
        snapshot.write_bytes(b"newer")
        document = build_inputs.snapshot("alpine", "alpine",
                                         build_inputs.parse_inputs(
                                             [f"index={first}", f"index={snapshot}"]))
        hashes = sorted(item["sha256"] for item in document["inputs"])
        self.assertEqual(len(hashes), 2)
        self.assertEqual(hashes, sorted([build_inputs.digest(first),
                                         build_inputs.digest(snapshot)]))

    def test_an_unknown_role_is_refused(self):
        with self.assertRaises(ValueError):
            build_inputs.entry("snapshot", self.write("x"))

    def test_a_missing_input_is_refused(self):
        with self.assertRaises(ValueError) as raised:
            build_inputs.entry("base", self.base / "absent")
        self.assertIn("Missing input file", str(raised.exception))

    def test_an_unlabelled_value_is_refused(self):
        with self.assertRaises(ValueError):
            build_inputs.parse_inputs(["nura_pmaports/base.tar.gz"])

    def test_the_written_record_sorts_inputs_for_stable_bytes(self):
        packages = [self.write(f"pkg{index}.pkg.tar.xz", bytes([index])) for index in (2, 0, 1)]
        target = build_inputs.write(self.base, "pacman", "arch",
                                    [build_inputs.entry("package", path) for path in packages])
        self.assertEqual(target.name, build_inputs.NAME)
        document = json.loads(target.read_text())
        self.assertEqual([item["file"] for item in document["inputs"]],
                         ["pkg0.pkg.tar.xz", "pkg1.pkg.tar.xz", "pkg2.pkg.tar.xz"])
        self.assertTrue(target.read_text().endswith("\n"))


if __name__ == "__main__":
    unittest.main()
