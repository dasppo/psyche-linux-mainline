# SPDX-License-Identifier: GPL-3.0-only
"""Exercise offline dpkg container setup without executing target payloads."""
from contextlib import contextmanager
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import install_dpkg_containers as containers


HOST_ALTERNATIVES = shutil.which("update-alternatives")
needs_alternatives = unittest.skipUnless(HOST_ALTERNATIVES, "host update-alternatives is required")
NFT = "/usr/sbin/iptables-nft"
STATE_TEXT = """manual
/usr/sbin/iptables
iptables-save
/usr/sbin/iptables-save
iptables-restore
/usr/sbin/iptables-restore

/usr/sbin/iptables-legacy
10
/usr/sbin/iptables-legacy-save
/usr/sbin/iptables-legacy-restore

"""


class SyntheticContainersTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.outside = self.base / "host-markers"
        for relative in ("var/lib/dpkg/alternatives/iptables", "var/log/alternatives.log",
                         "etc/alternatives/iptables", "usr/sbin/xtables-legacy-multi"):
            file = self.outside / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"host marker must remain unchanged\n")
        self.real_run = subprocess.run
        self.sequence = 0
        self.stage()

    def stage(self):
        self.root = self.base / f"rootfs-{self.sequence}"
        self.sequence += 1
        self.root.mkdir()
        self.tree = containers.RootTree(self.root)
        # Keep the normal fixture complete; ownership changes are checked and
        # emulated during installation so these tests also run unprivileged.
        for path in ("/etc/alternatives", "/var/lib/dpkg/alternatives", "/var/log"):
            self.physical(path).mkdir(parents=True, exist_ok=True)
        for path in ("/usr/bin/docker", "/usr/sbin/xtables-legacy-multi",
                     "/usr/sbin/xtables-nft-multi"):
            # No shebang or valid executable header: these bytes cannot run.
            self.put(path, b"inert synthetic target payload\n", 0o755)
        for backend in ("legacy", "nft"):
            for suffix in ("", "-save", "-restore"):
                self.link(f"/usr/sbin/iptables-{backend}{suffix}", f"xtables-{backend}-multi")

    def physical(self, path):
        self.assertTrue(path.startswith("/") and ".." not in Path(path).parts)
        file = self.root / path.lstrip("/")
        self.assertTrue(file.parent.resolve().is_relative_to(self.root))
        return file

    def put(self, path, data, mode=0o644):
        file = self.physical(path)
        self.assertFalse(file.is_symlink())
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data.encode() if isinstance(data, str) else data)
        file.chmod(mode)

    def link(self, path, target):
        file = self.physical(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        if file.is_symlink():
            file.unlink()
        elif file.is_dir():
            self.assertEqual(tuple(file.iterdir()), ())
            self.assertTrue(file.resolve().is_relative_to(self.root))
            file.rmdir()
        else:
            self.assertFalse(file.exists())
        file.symlink_to(target)

    @staticmethod
    def snapshot(folder):
        result = {}
        for file in sorted(folder.rglob("*")):
            metadata = file.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                content = os.readlink(file)
            elif stat.S_ISREG(metadata.st_mode):
                content = file.read_bytes()
            else:
                content = None
            result[str(file.relative_to(folder))] = (
                metadata.st_mode, metadata.st_uid, metadata.st_gid, metadata.st_mtime_ns, content)
        return result

    @staticmethod
    def clean_environment():
        return {name: value for name, value in os.environ.items()
                if name not in ("DPKG_ROOT", "DPKG_ADMINDIR")}

    def host(self, *arguments):
        return self.real_run(["update-alternatives", "--root", str(self.root), *arguments],
                             check=True, capture_output=True, text=True,
                             env=self.clean_environment())

    def register(self, alternative, priority, extra=False, omit=()):
        arguments = ["--install", containers.MASTER, "iptables", alternative, str(priority)]
        for name, (link, _target) in containers.SLAVES.items():
            if name not in omit:
                target = alternative + name.removeprefix("iptables")
                arguments += ["--slave", link, name, target]
        if extra:
            self.put("/usr/share/man/man8/iptables-legacy.8.gz", b"synthetic manual payload\n")
            arguments += ["--slave", "/usr/share/man/man8/iptables.8.gz", "iptables.8.gz",
                          "/usr/share/man/man8/iptables-legacy.8.gz"]
        self.host(*arguments)

    @contextmanager
    def offline_mutations(self):
        """Keep ownership emulation and every write inside this temporary tree."""
        def own_path(path, uid, gid):
            file = Path(path)
            self.assertTrue(file.parent.resolve().is_relative_to(self.root))
            file.lstat()
            self.assertEqual((uid, gid), (0, 0))

        def own_database(descriptor, uid, gid):
            metadata = os.fstat(descriptor)
            directory = self.tree.path("/var/lib/dpkg/alternatives")
            inodes = {(entry.stat().st_dev, entry.stat().st_ino)
                      for entry in directory.iterdir()
                      if entry.name.startswith(".iptables.") and entry.is_file()}
            self.assertIn((metadata.st_dev, metadata.st_ino), inodes)
            self.assertTrue(stat.S_ISREG(metadata.st_mode))
            self.assertEqual(metadata.st_nlink, 1)
            existing = directory / "iptables"
            expected = ((existing.stat().st_uid, existing.stat().st_gid)
                        if existing.exists() else (0, 0))
            self.assertEqual((uid, gid), expected)

        with mock.patch.object(os, "chown", side_effect=own_path), \
                mock.patch.object(os, "lchown", side_effect=own_path), \
                mock.patch.object(os, "fchown", side_effect=own_database), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError(
                    "offline installation must not start a child process")) as popen, \
                mock.patch.object(os, "system", side_effect=AssertionError(
                    "offline installation must not start a shell")) as system:
            try:
                yield
            finally:
                popen.assert_not_called()
                system.assert_not_called()

    def install(self):
        with self.offline_mutations():
            containers.install(self.root)

    def query(self):
        text = self.host("--query", "iptables").stdout
        return dict(line.split(": ", 1) for line in text.splitlines()
                    if ": " in line and not line.startswith(" "))

    def audit(self):
        containers.audit_containers(self.tree, lambda path: self.tree.path(path).is_file())

    def assert_manual_legacy(self):
        self.audit()
        fields = self.query()
        self.assertEqual(fields["Status"], "manual")
        self.assertEqual(fields["Value"], containers.LEGACY)
        self.assertEqual(self.tree.link("/etc/alternatives/iptables"), containers.LEGACY)
        for name, (link, target) in containers.SLAVES.items():
            self.assertEqual(self.tree.link(link), "/etc/alternatives/" + name)
            self.assertEqual(self.tree.link("/etc/alternatives/" + name), target)

    def reject_install(self, message):
        before = self.snapshot(self.outside)
        root_before = self.snapshot(self.root)
        with self.offline_mutations():
            with self.assertRaisesRegex(ValueError, message):
                containers.install(self.root)
        self.assertEqual(self.snapshot(self.root), root_before)
        self.assertEqual(self.snapshot(self.outside), before)

    @needs_alternatives
    def test_fresh_root_gets_real_manual_legacy_registration(self):
        self.assertIsNone(self.tree.read(containers.STATE))
        self.install()
        self.assert_manual_legacy()
        self.assertEqual(self.tree.link(containers.MASTER), "/etc/alternatives/iptables")
        state = containers.alternatives_state(self.tree.read(containers.STATE))
        self.assertEqual(state["link"], "/usr/sbin/iptables")
        self.assertEqual(state["choices"][containers.LEGACY], {
            "iptables-save": "/usr/sbin/iptables-legacy-save",
            "iptables-restore": "/usr/sbin/iptables-legacy-restore"})

    @needs_alternatives
    def test_existing_automatic_nft_selection_is_changed_to_manual_legacy(self):
        self.register(containers.LEGACY, 10)
        self.register(NFT, 50)
        self.assertEqual(self.query()["Status"], "auto")
        self.assertEqual(self.query()["Value"], NFT)
        self.install()
        self.assert_manual_legacy()
        self.assertIn(NFT, containers.alternatives_state(self.tree.read(containers.STATE))["choices"])

    @needs_alternatives
    def test_later_high_priority_nft_registration_preserves_manual_legacy(self):
        self.install()
        # This is the alternatives operation of a later package registration;
        # no maintainer script or target executable is run.
        self.register(NFT, 500)
        self.assert_manual_legacy()
        self.assertEqual(self.query()["Best"], NFT)
        self.host("--auto", "iptables")
        self.assertEqual(self.query()["Value"], NFT)
        with self.assertRaisesRegex(ValueError, "persistently select legacy in manual mode"):
            self.audit()

    @needs_alternatives
    def test_existing_extra_slave_and_priority_survive_selection(self):
        self.register(containers.LEGACY, 37, extra=True)
        before = self.tree.read(containers.STATE)
        self.install()
        self.assert_manual_legacy()
        self.assertEqual(self.tree.read(containers.STATE), before.replace(b"auto\n", b"manual\n", 1))
        self.assertEqual(self.tree.link("/etc/alternatives/iptables.8.gz"),
                         "/usr/share/man/man8/iptables-legacy.8.gz")

    @needs_alternatives
    def test_incomplete_slave_registration_is_rejected_without_changes(self):
        self.register(containers.LEGACY, 10, omit=("iptables-restore",))
        self.assertIsNone(self.tree.link("/etc/alternatives/iptables-restore"))
        self.reject_install("lacks a complete legacy registration")

    @needs_alternatives
    def test_reinstall_preserves_database_links_and_target_payloads(self):
        self.install()
        before = self.tree.read(containers.STATE)
        links = {path: self.tree.link(path) for path in (
            containers.MASTER, "/usr/sbin/iptables-save", "/usr/sbin/iptables-restore",
            "/etc/alternatives/iptables", "/etc/alternatives/iptables-save",
            "/etc/alternatives/iptables-restore")}
        payloads = {path: self.tree.read(path) for path in (
            "/usr/bin/docker", "/usr/sbin/xtables-legacy-multi", "/usr/sbin/xtables-nft-multi")}
        self.install()
        self.assert_manual_legacy()
        self.assertEqual(self.tree.read(containers.STATE), before)
        self.assertEqual({path: self.tree.link(path) for path in links}, links)
        self.assertEqual({path: self.tree.read(path) for path in payloads}, payloads)

    @needs_alternatives
    def test_log_links_and_targets_are_untouched(self):
        for target in ("in-root.log", str(self.outside / "var/log/alternatives.log"),
                       os.path.relpath(self.outside / "var/log/alternatives.log",
                                       self.physical("/var/log/alternatives.log").parent)):
            with self.subTest(target=target):
                self.stage()
                self.put("/var/log/in-root.log", b"initial log marker\n")
                self.link("/var/log/alternatives.log", target)
                before = self.snapshot(self.outside)
                logs_before = self.snapshot(self.physical("/var/log"))
                self.install()
                self.assert_manual_legacy()
                self.assertEqual(self.snapshot(self.physical("/var/log")), logs_before)
                self.assertEqual(self.snapshot(self.outside), before)

    @needs_alternatives
    def test_inherited_dpkg_paths_cannot_redirect_host_state(self):
        before = self.snapshot(self.outside)
        with mock.patch.dict(os.environ, {"DPKG_ROOT": str(self.outside),
                                          "DPKG_ADMINDIR": str(self.outside / "var/lib/dpkg")}):
            self.install()
            self.assert_manual_legacy()
        self.assertEqual(self.snapshot(self.outside), before)

    def test_missing_nonexecutable_or_directory_docker_cli_fails_before_host_process(self):
        for kind in ("missing", "nonexecutable", "directory"):
            with self.subTest(kind=kind):
                self.stage()
                file = self.physical("/usr/bin/docker")
                if kind == "nonexecutable":
                    file.chmod(0o644)
                else:
                    file.unlink()
                    if kind == "directory":
                        file.mkdir()
                self.reject_install("executable regular file: /usr/bin/docker")

    def test_missing_legacy_slave_fails_before_host_process(self):
        self.physical("/usr/sbin/iptables-legacy-save").unlink()
        self.reject_install("must resolve literally to")

    def test_legacy_slave_pointing_to_nft_fails_before_host_process(self):
        self.link("/usr/sbin/iptables-legacy-save", "xtables-nft-multi")
        self.reject_install("must resolve literally to")

    @needs_alternatives
    def test_audit_rejects_a_slave_link_changed_to_nft(self):
        self.install()
        self.link("/etc/alternatives/iptables-save", "/usr/sbin/iptables-nft-save")
        with self.assertRaisesRegex(ValueError, "links do not match the selected legacy choice"):
            self.audit()

    @needs_alternatives
    def test_audit_rejects_automatic_mode_and_inconsistent_slave_database(self):
        self.install()
        original = self.tree.read(containers.STATE)
        for changed in (original.replace(b"manual\n", b"auto\n", 1),
                        original.replace(b"/usr/sbin/iptables-legacy-save\n",
                                         b"/usr/sbin/iptables-nft-save\n")):
            with self.subTest(data=changed):
                self.assertNotEqual(changed, original)
                self.put(containers.STATE, changed)
                with self.assertRaisesRegex(ValueError, "persistently select legacy in manual mode"):
                    self.audit()
        self.put(containers.STATE, original)
        self.audit()

    def test_relative_escaping_metadata_symlinks_are_rejected_without_changes(self):
        for path in ("/var/lib/dpkg/alternatives", containers.STATE, "/etc/alternatives"):
            with self.subTest(path=path):
                self.stage()
                destination = self.outside / path.lstrip("/")
                target = os.path.relpath(destination, self.physical(path).parent)
                self.link(path, target)
                message = ("database must be a single-link regular file"
                           if path == containers.STATE else "Rootfs path escapes its root")
                self.reject_install(message)

    def test_absolute_metadata_parent_links_remain_inside_target_root(self):
        for path in ("/var/lib/dpkg/alternatives", "/etc/alternatives"):
            with self.subTest(path=path):
                self.stage()
                destination = self.outside / path.lstrip("/")
                self.link(path, str(destination))
                before = self.snapshot(self.outside)
                self.install()
                self.audit()
                resolved = self.tree.path(path)
                self.assertEqual(resolved, self.root / str(destination).lstrip("/"))
                self.assertTrue(resolved.is_dir())
                self.assertTrue(self.tree.path(containers.STATE).is_file())
                self.assertEqual(self.snapshot(self.outside), before)

    def test_absolute_database_leaf_link_is_rejected_without_changes(self):
        self.link(containers.STATE, str(self.outside / containers.STATE.lstrip("/")))
        self.reject_install("database must be a single-link regular file")

    def test_absolute_legacy_payload_link_is_resolved_inside_target_root(self):
        self.link(containers.LEGACY, containers.LEGACY_MULTI)
        before = self.snapshot(self.outside)
        self.install()
        self.audit()
        self.assertEqual(self.tree.path(containers.LEGACY), self.physical(containers.LEGACY_MULTI))
        self.assertEqual(self.tree.read(containers.LEGACY), b"inert synthetic target payload\n")
        self.assertEqual(self.snapshot(self.outside), before)

    def test_relative_legacy_payload_escape_is_rejected_before_host_process(self):
        target = os.path.relpath(self.outside / "usr/sbin/xtables-legacy-multi",
                                 self.physical(containers.LEGACY).parent)
        self.link(containers.LEGACY, target)
        self.reject_install("Rootfs path escapes its root")

    def test_existing_database_cannot_satisfy_selected_target_from_host_path(self):
        self.link("/opt/external", str(self.outside))
        state = containers.alternatives_state(STATE_TEXT.encode())
        state["slaves"]["iptables.8.gz"] = "/usr/share/man/man8/iptables.8.gz"
        state["choices"][containers.LEGACY]["iptables.8.gz"] = (
            "/opt/external/var/lib/dpkg/alternatives/iptables")
        self.put(containers.STATE, containers.serialize_state(state))
        self.assertTrue((self.outside / "var/lib/dpkg/alternatives/iptables").is_file())
        self.reject_install("Missing selected IPv4 iptables alternative target")

    def test_unselected_choice_does_not_follow_absolute_host_paths(self):
        state = containers.alternatives_state(STATE_TEXT.encode())
        old = str(self.outside / "usr/sbin/xtables-legacy-multi")
        state["choices"][old] = dict(state["choices"][containers.LEGACY])
        state["priorities"][old] = "50"
        encoded = containers.serialize_state(state)
        self.put(containers.STATE, encoded)
        before = self.snapshot(self.outside)
        self.install()
        self.audit()
        self.assertEqual(self.tree.read(containers.STATE), encoded)
        self.assertEqual(self.snapshot(self.outside), before)

    def test_malformed_and_relative_database_paths_fail_before_host_process(self):
        broken = (
            STATE_TEXT.replace("manual\n", "unknown\n", 1),
            STATE_TEXT.replace("/usr/sbin/iptables\n", "../host/iptables\n", 1),
            STATE_TEXT.replace("iptables-save\n/usr/sbin/iptables-save\n",
                               "../bad\n/usr/sbin/iptables-save\n", 1),
            STATE_TEXT.replace("\n10\n", "\nnot-a-priority\n"),
            STATE_TEXT.replace("/usr/sbin/iptables-legacy-save\n", "../outside/save\n"),
            STATE_TEXT.rsplit("/usr/sbin/iptables-legacy-restore\n", 1)[0],
            STATE_TEXT + "\ntrailing data\n",
        )
        for data in broken:
            with self.subTest(data=data):
                self.stage()
                self.put(containers.STATE, data)
                self.reject_install("Malformed|Incomplete|Trailing|paths must be absolute")

    def test_directory_cannot_be_used_as_the_alternatives_database(self):
        self.physical(containers.STATE).mkdir()
        self.reject_install("database must be a single-link regular file")

    def test_hardlinked_database_is_rejected_without_changing_its_alias(self):
        self.put(containers.STATE, STATE_TEXT)
        alias = self.outside / "linked-iptables-database"
        os.link(self.physical(containers.STATE), alias)
        self.reject_install("database must be a single-link regular file")


if __name__ == "__main__":
    unittest.main()
