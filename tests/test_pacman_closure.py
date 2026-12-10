# SPDX-License-Identifier: GPL-3.0-only
import gzip
import io
import sys
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import pacman_closure  # noqa: E402


def desc(name, version, depends=(), provides=(), repo_filename=None):
    lines = ["%FILENAME%", repo_filename or f"{name}-{version}-aarch64.pkg.tar.xz", "",
             "%NAME%", name, "", "%VERSION%", version, "", "%ARCH%", "aarch64", "",
             "%CSIZE%", "1024", "", "%SHA256SUM%", "0" * 64, ""]
    if provides:
        lines += ["%PROVIDES%"] + list(provides) + [""]
    return "\n".join(lines)


def depends_file(entries):
    return "\n".join(["%DEPENDS%"] + list(entries) + [""]) if entries else ""


def write_database(path, packages):
    """Write a sync database: {name: (version, depends, provides)}."""
    with tarfile.open(path, "w:gz") as archive:
        for name, (version, dependencies, provided) in packages.items():
            payloads = {"desc": desc(name, version, provides=provided),
                        "depends": depends_file(dependencies)}
            for filename, text in payloads.items():
                data = text.encode()
                info = tarfile.TarInfo(f"{name}-{version}/{filename}")
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))


class Sections(unittest.TestCase):
    def test_sections_split_on_the_percent_markers(self):
        parsed = pacman_closure.parse_sections("%NAME%\nacl\n\n%DEPENDS%\nglibc\n")
        self.assertEqual(parsed["NAME"], ["acl"])
        self.assertEqual(parsed["DEPENDS"], ["glibc"])

    def test_blank_lines_end_a_section(self):
        parsed = pacman_closure.parse_sections("%NAME%\nacl\n\nglibc\n")
        self.assertEqual(parsed["NAME"], ["acl"])


class Specs(unittest.TestCase):
    def test_a_plain_name_survives(self):
        self.assertEqual(pacman_closure.spec_name("glibc"), "glibc")

    def test_a_version_constraint_is_dropped(self):
        self.assertEqual(pacman_closure.spec_name("systemd>=255"), "systemd")

    def test_a_soname_provide_keeps_only_the_library_name(self):
        self.assertEqual(pacman_closure.spec_name("libacl.so=1-64"), "libacl.so")

    def test_an_optional_dependency_description_is_dropped(self):
        self.assertEqual(pacman_closure.spec_name("btrfs-progs: btrfs backend"),
                         "btrfs-progs")


class Resolution(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.pool = self.root / "pool"
        self.pool.mkdir()
        self.core = self.root / "core.db"
        self.extra = self.root / "extra.db"
        write_database(self.core, {
            "glibc": ("2.40-1", (), ()),
            "libacl": ("2.4.0-1", ("glibc",), ("libacl.so=1-64",)),
        })
        write_database(self.extra, {
            "docker": ("1:29.10.1-1", ("glibc", "runc", "libacl.so=1-64"), ()),
            "runc": ("1.6.0-1", ("libacl.so=1-64",), ()),
        })

    def touch(self, *names):
        for name in names:
            (self.pool / name).write_bytes(b"payload")

    def load(self):
        return pacman_closure.load_databases([self.core, self.extra])

    def test_a_dependency_is_followed_transitively(self):
        packages, provides = self.load()
        self.touch("docker-1:29.10.1-1-aarch64.pkg.tar.xz",
                   "runc-1.6.0-1-aarch64.pkg.tar.xz",
                   "libacl-2.4.0-1-aarch64.pkg.tar.xz",
                   "glibc-2.40-1-aarch64.pkg.tar.xz")
        files, plan = pacman_closure.resolve(packages, provides, set(), ["docker"],
                                             self.pool)
        self.assertEqual(sorted(plan), ["docker", "glibc", "libacl", "runc"])
        self.assertEqual(len(files), 4)

    def test_a_soname_dependency_resolves_through_provides(self):
        packages, provides = self.load()
        self.touch("libacl-2.4.0-1-aarch64.pkg.tar.xz")
        files, plan = pacman_closure.resolve(packages, provides, {"glibc"},
                                             ["libacl.so"], self.pool)
        self.assertEqual(list(plan), ["libacl"])
        self.assertEqual([path.name for path in files],
                         ["libacl-2.4.0-1-aarch64.pkg.tar.xz"])

    def test_an_installed_name_is_not_resolved_again(self):
        packages, provides = self.load()
        files, plan = pacman_closure.resolve(packages, provides,
                                             {"glibc", "runc", "libacl.so"},
                                             ["runc"], self.pool)
        self.assertEqual(plan, {})
        self.assertEqual(files, [])

    def test_core_wins_when_two_repositories_hold_the_name(self):
        write_database(self.extra, {
            "runc": ("1.6.0-1", (), ()),
            "glibc": ("2.40-1", (), ()),
        })
        packages, provides = self.load()
        self.touch("glibc-2.40-1-aarch64.pkg.tar.xz")
        _, plan = pacman_closure.resolve(packages, provides, set(), ["glibc"], self.pool)
        self.assertEqual(plan["glibc"]["repo"], "core")

    def test_an_unknown_name_is_a_resolution_error(self):
        packages, provides = self.load()
        with self.assertRaises(pacman_closure.ResolutionError) as caught:
            pacman_closure.resolve(packages, provides, set(), ["podman"], self.pool)
        self.assertIn("podman", str(caught.exception))

    def test_a_package_missing_from_the_pool_is_reported(self):
        packages, provides = self.load()
        with self.assertRaises(pacman_closure.ResolutionError) as caught:
            pacman_closure.resolve(packages, provides, set(), ["runc"], self.pool)
        self.assertIn("runc-1.6.0-1-aarch64.pkg.tar.xz", str(caught.exception))

    def test_a_plan_can_be_made_before_the_pool_is_filled(self):
        packages, provides = self.load()
        files, plan = pacman_closure.resolve(packages, provides, set(), ["runc"],
                                             self.pool, allow_missing_pool=True)
        self.assertEqual(files, [])
        self.assertEqual(sorted(plan), ["glibc", "libacl", "runc"])

    def test_the_local_database_counts_as_installed(self):
        local = self.root / "local"
        (local / "runc-1.6.0-1").mkdir(parents=True)
        (local / "runc-1.6.0-1/desc").write_text(desc("runc", "1.6.0-1"))
        (local / "runc-1.6.0-1/depends").write_text("")
        installed = pacman_closure.load_local(local)
        self.assertEqual(installed, {"runc"})

    def test_local_provides_count_as_installed(self):
        local = self.root / "local"
        (local / "libacl-2.4.0-1").mkdir(parents=True)
        (local / "libacl-2.4.0-1/desc").write_text(
            desc("libacl", "2.4.0-1", provides=["libacl.so=1-64"]))
        (local / "libacl-2.4.0-1/depends").write_text("")
        self.assertIn("libacl.so", pacman_closure.load_local(local))


class CommandLine(unittest.TestCase):
    def test_a_plan_is_written_and_paths_are_printed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            pool = root / "pool"
            pool.mkdir()
            (pool / "runc-1.6.0-1-aarch64.pkg.tar.xz").write_bytes(b"payload")
            database = root / "core.db"
            write_database(database, {"runc": ("1.6.0-1", (), ())})
            plan = root / "plan.json"
            result = pacman_closure.main(["--db", str(database), "--pool", str(pool),
                                          "--request", "runc", "--plan", str(plan)])
            self.assertEqual(result, 0)
            self.assertIn("runc-1.6.0-1-aarch64.pkg.tar.xz", plan.read_text())

    def test_an_unreadable_database_fails_instead_of_guessing(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "core.db"
            database.write_bytes(gzip.compress(b"not a tar"))
            result = pacman_closure.main(["--db", str(database),
                                          "--pool", directory, "--request", "runc"])
            self.assertEqual(result, 1)


if __name__ == "__main__":
    unittest.main()
