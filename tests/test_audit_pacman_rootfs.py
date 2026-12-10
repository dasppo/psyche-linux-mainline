# SPDX-License-Identifier: GPL-3.0-only
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import audit_pacman_rootfs  # noqa: E402


DESC = """\
%NAME%
docker

%VERSION%
1:29.10.1-1

%DESC%
Packager for containers

%SIZE%
220000000
"""


class LocalDatabase(unittest.TestCase):
    def test_a_complete_entry_reports_its_identity(self):
        self.assertEqual(
            audit_pacman_rootfs.parse_local_entry("docker-1:29.10.1-1", DESC),
            ("docker", "1:29.10.1-1"))

    def test_an_entry_without_a_name_is_rejected(self):
        with self.assertRaises(ValueError) as caught:
            audit_pacman_rootfs.parse_local_entry("docker-1:29.10.1-1",
                                                  "%VERSION%\n1:29.10.1-1\n")
        self.assertIn("incomplete", str(caught.exception))

    def test_a_directory_that_disagrees_with_its_record_is_rejected(self):
        with self.assertRaises(ValueError) as caught:
            audit_pacman_rootfs.parse_local_entry("docker-1.0-1", DESC)
        self.assertIn("does not match its record", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
