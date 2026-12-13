# SPDX-License-Identifier: GPL-3.0-only
"""Exercise real host GVDB input and the offline dconf process boundary.

The small record locator below only finds fields in a host-compiled fixture; it
is not a second validator. Corruptions go through the public preflight entry so
failure must leave an actual staged user database and monitor layout unchanged.
No target executable, service, session bus or privileged filesystem is used.
"""
import fcntl
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import gnome_dconf
import gnome_user_settings

HOST_DCONF = next((path.resolve() for path in (Path("/usr/bin/dconf"), Path("/bin/dconf"))
                   if path.is_file() and os.access(path, os.X_OK)), None)
REAL_POPEN = subprocess.Popen
RECORD = struct.Struct("<IIIHBBII")
SETTINGS = b"""[org/gnome/desktop/interface]
scaling-factor=uint32 1

[org/example/offline]
alpha='alpha'
bravo='bravo'
counter=uint64 1099511627776
bytes=@ay [0x00, 0x01, 0xff]
nested=(uint32 7, <'inner'>, [true, false])
flag=true
floating=nan
"""


def records(data):
    """Locate GVDB fields using the published little-endian record layout."""
    table_start, table_end = struct.unpack_from("<II", data, 16)
    bloom, buckets = struct.unpack_from("<II", data, table_start)
    if bloom & 0x07FFFFFF:
        raise AssertionError("The fixture compiler unexpectedly used bloom words")
    first = table_start + 8 + buckets * 4
    result = []
    for offset in range(first, table_end, RECORD.size):
        value_hash, parent, key_start, key_size, kind, unused, start, end = RECORD.unpack_from(data, offset)
        result.append({"offset": offset, "hash": value_hash, "parent": parent,
                       "key_start": key_start, "key_size": key_size,
                       "fragment": data[key_start:key_start + key_size].decode("ascii"),
                       "kind": chr(kind), "start": start, "end": end})
    return result


def record(data, fragment):
    matches = [item for item in records(data) if item["fragment"] == fragment]
    if len(matches) != 1:
        raise AssertionError(f"Fixture does not have one {fragment!r} record")
    return matches[0]


def value_payloads(data):
    return {item["fragment"]: data[item["start"]:item["end"]]
            for item in records(data) if item["kind"] == "v"}


def alternate_nan(data):
    item = record(data, "floating")
    if data[item["end"] - 2:item["end"]] != b"\x00d" or item["end"] - item["start"] != 10:
        raise AssertionError("Fixture floating value is not a serialized double")
    result = bytearray(data)
    bits = 0x7FF8000000000042
    if result[item["start"]:item["start"] + 8] == struct.pack("<Q", bits):
        bits += 1
    struct.pack_into("<Q", result, item["start"], bits)
    return bytes(result)


def compile_fixture(directory, contents):
    source = directory / "keyfiles"
    source.mkdir(mode=0o700)
    (source / "settings").write_bytes(contents)
    output = directory / "database"
    profile = directory / "profile"
    profile.write_text(f"file-db:{output}\n", encoding="ascii")
    environment = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "HOME": str(directory),
                   "DCONF_PROFILE": str(profile),
                   "DBUS_SESSION_BUS_ADDRESS": f"unix:path={directory}/no-session-bus",
                   "DBUS_SYSTEM_BUS_ADDRESS": f"unix:path={directory}/no-system-bus"}
    result = subprocess.run([str(HOST_DCONF), "compile", str(output), str(source)],
                            stdin=subprocess.DEVNULL, capture_output=True, env=environment,
                            cwd=directory, timeout=10, check=True, close_fds=True)
    if result.stdout or result.stderr:
        raise AssertionError("The fixture compiler emitted diagnostics")
    return output.read_bytes()


def snapshot(root):
    result = {}
    for path in (root, *sorted(root.rglob("*"))):
        metadata = path.lstat()
        result[path.relative_to(root).as_posix()] = (
            metadata.st_ino, metadata.st_mode, metadata.st_uid, metadata.st_gid,
            metadata.st_nlink, metadata.st_mtime_ns,
            path.read_bytes() if stat.S_ISREG(metadata.st_mode) else None)
    return result


@unittest.skipUnless(HOST_DCONF is not None and sys.byteorder == "little",
                     "a little-endian host and host dconf are required")
class OfflineBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix="psyche-gvdb-fixture-")
        cls.addClassCleanup(temporary.cleanup)
        cls.fixture = compile_fixture(Path(temporary.name), SETTINGS)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="psyche-gvdb-target-")
        self.addCleanup(temporary.cleanup)
        self.target = Path(temporary.name)
        self.home = self.target / "home/tablet"
        self.database = self.home / ".config/dconf/user"
        self.database.parent.mkdir(parents=True, mode=0o700)
        self.database.parent.chmod(0o700)
        self.database.write_bytes(self.fixture)
        self.database.chmod(0o600)
        self.layout = self.home / ".config/monitors.xml"
        self.layout.write_bytes(b'<monitors version="2"><configuration/></monitors>\n')
        self.layout.chmod(0o600)
        metadata = self.home.stat()
        self.account = {"home": "/home/tablet", "uid": metadata.st_uid, "gid": metadata.st_gid}

    def path(self, path):
        self.assertTrue(path.startswith("/"))
        self.assertNotIn("..", Path(path).parts)
        return self.target / path.lstrip("/")

    def read(self, path):
        file = self.path(path)
        return file.read_bytes() if file.is_file() else None

    def metadata(self, path):
        try:
            info = self.path(path).stat()
        except FileNotFoundError:
            return None
        return stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid

    def link(self, path):
        file = self.path(path)
        return file.readlink().as_posix() if file.is_symlink() else None

    def children(self, path):
        file = self.path(path)
        info = file.stat()
        if stat.S_ISDIR(info.st_mode):
            return tuple(sorted(child.name for child in file.iterdir()))
        self.assertTrue(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        return None

    def preflight(self):
        return gnome_user_settings.preflight(self.read, self.metadata, self.link,
                                             self.children, self.account)

    def reject(self, data=None, pattern=None, operation=None):
        if data is not None:
            self.database.write_bytes(data)
        before = snapshot(self.target)
        try:
            context = (self.assertRaisesRegex(ValueError, pattern) if pattern
                       else self.assertRaises(ValueError))
            with context as caught:
                (operation or self.preflight)()
        finally:
            self.assertEqual(snapshot(self.target), before,
                             "Failed validation changed the staged target")
        return caught.exception

    def reject_before_host(self, data, pattern=None):
        with mock.patch.object(gnome_dconf.subprocess, "Popen") as launch:
            launch.side_effect = AssertionError("Malformed GVDB reached a host command")
            self.reject(data, pattern)
            launch.assert_not_called()


class UserDatabaseModeTests(OfflineBoundary):
    def test_plan_retains_the_mode_validated_before_reading_database_bytes(self):
        for initial, changed in ((0o600, 0o644), (0o644, 0o600)):
            with self.subTest(initial=oct(initial)):
                self.database.chmod(initial)
                reads = []

                def read_then_change_mode(path):
                    data = self.read(path)
                    if path == "/home/tablet/.config/dconf/user":
                        self.database.chmod(changed)
                        reads.append(path)
                    return data

                plan = gnome_user_settings.preflight(
                    read_then_change_mode, self.metadata, self.link, self.children, self.account)
                self.assertEqual(reads, ["/home/tablet/.config/dconf/user"])
                self.assertEqual(plan.old_database_mode, initial)
                self.assertEqual(plan.old_database, self.fixture)
                before = snapshot(self.target)
                with self.assertRaisesRegex(ValueError, "owner, mode or link count"):
                    gnome_user_settings.apply(self.target, plan)
                self.assertEqual(snapshot(self.target), before)

    def test_noncanonical_writable_and_special_modes_are_rejected_before_host_work(self):
        self.database.write_bytes(gnome_dconf.scale_database(self.fixture))
        modes = (0o400, 0o440, 0o444, 0o640, 0o660, 0o664, 0o666,
                 0o602, 0o604, 0o622, 0o646, 0o755,
                 0o1600, 0o1644, 0o2600, 0o2644, 0o4600, 0o4644)
        for mode in modes:
            for operation in (self.preflight, self.audit):
                with self.subTest(mode=oct(mode), operation=operation.__name__):
                    self.database.chmod(mode)
                    self.assertEqual(stat.S_IMODE(self.database.stat().st_mode), mode)
                    with mock.patch.object(gnome_dconf.subprocess, "Popen") as launch:
                        self.reject(pattern="owner or mode", operation=operation)
                    launch.assert_not_called()

    def audit(self):
        return gnome_user_settings.audit(self.read, self.metadata, self.link,
                                         self.children, self.account)


class GvdbInputTests(OfflineBoundary):
    def test_real_database_changes_only_the_typed_scale_payload(self):
        before = snapshot(self.target)
        original = value_payloads(self.fixture)
        self.assertEqual(original["scaling-factor"], b"\x01\x00\x00\x00\x00u")
        updated = gnome_dconf.scale_database(self.fixture)
        actual = value_payloads(updated)
        self.assertEqual(actual.pop("scaling-factor"), b"\x02\x00\x00\x00\x00u")
        original.pop("scaling-factor")
        self.assertEqual(actual, original)
        self.assertEqual(gnome_dconf.read_database(updated)[gnome_dconf.SCALING_KEY], "uint32 2")
        self.assertEqual(gnome_dconf.scale_database(updated), updated)
        self.assertEqual(snapshot(self.target), before)

    def test_new_database_contains_only_one_uint32_scale(self):
        data = gnome_dconf.scale_database(None)
        self.assertEqual(gnome_dconf.raw_values(data),
                         {gnome_dconf.SCALING_KEY: b"\x02\x00\x00\x00\x00u"})

    def test_empty_and_truncated_databases_fail_before_any_host_command(self):
        for data in (b"", b"GVariant", self.fixture[:23], self.fixture[:-1]):
            with self.subTest(length=len(data)):
                self.reject_before_host(data)

    def test_unsupported_header_and_table_lengths_are_rejected(self):
        table_start, table_end = struct.unpack_from("<II", self.fixture, 16)
        mutations = {
            "signature": (0, b"not-gvdb"),
            "version": (8, struct.pack("<I", 1)),
            "options": (12, struct.pack("<I", 1)),
            "root-before-header": (16, struct.pack("<I", 20)),
            "root-unaligned": (16, struct.pack("<I", table_start + 1)),
            "root-empty": (20, struct.pack("<I", table_start)),
            "root-past-eof": (20, struct.pack("<I", len(self.fixture) + 4)),
            "hash-header-truncated": (20, struct.pack("<I", table_start + 4)),
            "item-array-truncated": (20, struct.pack("<I", table_end - 1)),
            "bloom-words": (table_start, struct.pack("<I", 1)),
            "no-buckets": (table_start + 4, struct.pack("<I", 0)),
            "too-many-buckets": (table_start + 4, struct.pack("<I", 0xFFFFFFFF)),
            "first-bucket-unreachable": (table_start + 8, struct.pack("<I", 1)),
            "bucket-past-items": (table_start + 12, struct.pack("<I", 0xFFFFFFFF)),
        }
        for label, (offset, replacement) in mutations.items():
            with self.subTest(label=label):
                damaged = bytearray(self.fixture)
                damaged[offset:offset + len(replacement)] = replacement
                self.reject_before_host(bytes(damaged))

    def test_invalid_item_ranges_types_and_alignment_are_rejected(self):
        item = record(self.fixture, "alpha")
        offset = item["offset"]
        mutations = {
            "key-before-data": (offset + 8, "I", 0),
            "key-past-eof": (offset + 8, "I", len(self.fixture)),
            "empty-key": (offset + 12, "H", 0),
            "key-length-overflow": (offset + 12, "H", 0xFFFF),
            "nested-table-type": (offset + 14, "B", ord("H")),
            "reserved-byte": (offset + 15, "B", 1),
            "payload-unaligned": (offset + 16, "I", item["start"] + 1),
            "payload-empty": (offset + 20, "I", item["start"]),
            "payload-past-eof": (offset + 20, "I", len(self.fixture) + 1),
        }
        for label, (position, kind, value) in mutations.items():
            with self.subTest(label=label):
                damaged = bytearray(self.fixture)
                struct.pack_into("<" + kind, damaged, position, value)
                self.reject_before_host(bytes(damaged))

    def test_table_overlap_and_shared_value_storage_are_rejected(self):
        alpha = record(self.fixture, "alpha")
        bravo = record(self.fixture, "bravo")
        damaged = bytearray(self.fixture)
        struct.pack_into("<II", damaged, alpha["offset"] + 16, 24, 32)
        self.reject_before_host(bytes(damaged), "Overlapping GVDB")
        damaged = bytearray(self.fixture)
        struct.pack_into("<II", damaged, alpha["offset"] + 16, bravo["start"], bravo["end"])
        self.reject_before_host(bytes(damaged))

    def test_unreferenced_trailing_bytes_are_not_ignored(self):
        for suffix in (b"\x00", b"unreferenced settings"):
            with self.subTest(suffix=suffix):
                self.reject_before_host(self.fixture + suffix, "Unreferenced trailing")

    def test_parent_indices_cycles_and_value_parents_are_rejected(self):
        items = records(self.fixture)
        directory = record(self.fixture, "offline/")
        value = record(self.fixture, "alpha")
        value_index = next(index for index, item in enumerate(items) if item == value)
        directory_index = next(index for index, item in enumerate(items) if item == directory)
        cases = (("out-of-range", directory, len(items), "parent index"),
                 ("self-cycle", directory, directory_index, "Cycle"),
                 ("value-parent", directory, value_index, "not a directory"))
        for label, item, parent, pattern in cases:
            with self.subTest(label=label):
                damaged = bytearray(self.fixture)
                struct.pack_into("<I", damaged, item["offset"] + 4, parent)
                self.reject_before_host(bytes(damaged), pattern)

    def test_duplicate_complete_keys_are_rejected_in_the_raw_table(self):
        alpha = record(self.fixture, "alpha")
        bravo = record(self.fixture, "bravo")
        self.assertEqual((alpha["parent"], alpha["key_size"]),
                         (bravo["parent"], bravo["key_size"]))
        damaged = bytearray(self.fixture)
        damaged[bravo["key_start"]:bravo["key_start"] + bravo["key_size"]] = b"alpha"
        self.reject_before_host(bytes(damaged), "Duplicate complete GVDB names")

    def test_bad_hashes_and_directory_child_lists_are_rejected(self):
        alpha = record(self.fixture, "alpha")
        directory = record(self.fixture, "offline/")
        first_child = struct.unpack_from("<I", self.fixture, directory["start"])[0]
        mutations = {
            "unreachable-hash": (alpha["offset"], alpha["hash"] ^ 1),
            "out-of-range-child": (directory["start"], len(records(self.fixture))),
            "duplicate-child": (directory["start"] + 4, first_child),
        }
        for label, (offset, value) in mutations.items():
            with self.subTest(label=label):
                damaged = bytearray(self.fixture)
                struct.pack_into("<I", damaged, offset, value)
                self.reject_before_host(bytes(damaged))
        damaged = bytearray(self.fixture)
        struct.pack_into("<I", damaged, directory["offset"] + 20, directory["end"] - 1)
        self.reject_before_host(bytes(damaged), "Truncated GVDB directory")

    def test_invalid_gvariants_are_rejected_before_dump_or_unwrap(self):
        alpha = record(self.fixture, "alpha")
        flag = record(self.fixture, "flag")
        mutations = {"invalid-type": (alpha["end"] - 1, ord("?")),
                     "invalid-utf8": (alpha["start"], 0xFF),
                     "embedded-string-nul": (alpha["start"] + 1, 0),
                     "nonnormal-bool": (flag["start"], 2)}
        for label, (offset, value) in mutations.items():
            with self.subTest(label=label):
                damaged = bytearray(self.fixture)
                damaged[offset] = value
                self.reject_before_host(bytes(damaged), "normal form")

    def test_a_normal_nan_that_loses_raw_bits_during_dump_compile_is_rejected(self):
        damaged = alternate_nan(self.fixture)
        self.assertNotEqual(value_payloads(damaged)["floating"],
                            value_payloads(self.fixture)["floating"])
        self.assertEqual(gnome_dconf.read_database(damaged), gnome_dconf.read_database(self.fixture))
        self.reject(damaged, "lossless text round trip")

    def test_final_compile_cannot_change_only_non_target_nan_bits(self):
        real_compile = gnome_dconf._Workspace.compile
        corrupted = []

        def compile_with_changed_nan(workspace, preserved=None):
            data = real_compile(workspace, preserved)
            if value_payloads(data)["scaling-factor"] == b"\x02\x00\x00\x00\x00u":
                corrupted.append(True)
                return alternate_nan(data)
            return data

        with mock.patch.object(gnome_dconf._Workspace, "compile", new=compile_with_changed_nan):
            self.reject(pattern="non-target.*payload")
        self.assertEqual(corrupted, [True])


class DumpAgreementTests(OfflineBoundary):
    def test_duplicate_missing_extra_and_disagreeing_dump_values_are_rejected(self):
        real_run = gnome_dconf._Workspace.run
        mutations = {
            "duplicate-key": lambda data: data.replace(b"alpha='alpha'\n", b"alpha='alpha'\nalpha='alpha'\n"),
            "duplicate-group": lambda data: data + b"\n[org/example/offline]\nextra=1\n",
            "missing-key": lambda data: data.replace(b"alpha='alpha'\n", b""),
            "extra-key": lambda data: data + b"\n[org/example/extra]\nextra=1\n",
            "disagreeing-value": lambda data: data.replace(b"alpha='alpha'", b"alpha='different'"),
            "truncated-record": lambda data: data.rstrip(b"\n"),
            "invalid-utf8": lambda data: data.replace(b"alpha='alpha'", b"alpha='\xff'"),
            "nul-record": lambda data: data + b"\x00\n",
        }
        for label, change in mutations.items():
            with self.subTest(label=label):
                def bad_dump(workspace, arguments, profile):
                    data = real_run(workspace, arguments, profile)
                    if arguments[0] == "dump":
                        result = change(data)
                        self.assertNotEqual(result, data, "The fixture did not contain the expected dump key")
                        return result
                    return data

                with mock.patch.object(gnome_dconf._Workspace, "run", new=bad_dump):
                    self.reject()


class HostIsolationTests(OfflineBoundary):
    def test_compile_and_dump_use_private_absolute_profiles_and_clean_environments(self):
        hostile = {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
                   "XDG_DATA_HOME": str(self.target), "XDG_CONFIG_DIRS": str(self.target),
                   "XDG_RUNTIME_DIR": str(self.target), "TMPDIR": str(self.target / "nonexistent"),
                   "PATH": str(self.target), "DCONF_PROFILE": str(self.database),
                   "LD_PRELOAD": "/nonexistent/hostile-preload.so", "LD_LIBRARY_PATH": str(self.target),
                   "FAKEROOTKEY": "must-not-inherit", "FAKED_MODE": "unknown-is-root",
                   "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/live-session",
                   "DBUS_SYSTEM_BUS_ADDRESS": "unix:path=/nonexistent/live-system",
                   "DBUS_STARTER_ADDRESS": "unix:path=/nonexistent/starter",
                   "DBUS_STARTER_BUS_TYPE": "session", "GSETTINGS_BACKEND": "dconf",
                   "GSETTINGS_SCHEMA_DIR": str(self.target), "PYTHONPATH": str(self.target)}
        before = snapshot(self.target)
        with mock.patch.dict(os.environ, hostile), \
                mock.patch.object(gnome_dconf.subprocess, "Popen", wraps=REAL_POPEN) as launch:
            with gnome_dconf._workspace() as workspace:
                private_root = workspace.root
                data = workspace.compile()
                workspace.checked(data)
                self.assertEqual([call.args[0][1] for call in launch.call_args_list], ["compile", "dump"])
                for call in launch.call_args_list:
                    arguments, options = call.args[0], call.kwargs
                    self.assertEqual(Path(arguments[0]), HOST_DCONF)
                    self.assertEqual(options["cwd"], private_root)
                    self.assertTrue(options["close_fds"])
                    self.assertTrue(options["start_new_session"])
                    self.assertEqual(options["stdin"], subprocess.DEVNULL)
                    self.assertEqual(options["stdout"], subprocess.PIPE)
                    self.assertEqual(options["stderr"], subprocess.PIPE)
                    environment = options["env"]
                    for variable in ("LD_PRELOAD", "LD_LIBRARY_PATH", "FAKEROOTKEY", "FAKED_MODE",
                                     "DBUS_STARTER_ADDRESS", "DBUS_STARTER_BUS_TYPE", "GSETTINGS_BACKEND",
                                     "GSETTINGS_SCHEMA_DIR", "PYTHONPATH"):
                        self.assertNotIn(variable, environment)
                    self.assertEqual(environment["PATH"], "/usr/bin:/bin")
                    for variable in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
                                     "XDG_RUNTIME_DIR", "XDG_CONFIG_DIRS", "XDG_DATA_DIRS", "TMPDIR",
                                     "GIO_MODULE_DIR", "GIO_EXTRA_MODULES"):
                        path = Path(environment[variable])
                        self.assertTrue(path.is_absolute() and path.is_relative_to(private_root))
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
                    profile = Path(environment["DCONF_PROFILE"])
                    self.assertTrue(profile.is_absolute() and profile.is_relative_to(private_root))
                    self.assertEqual(stat.S_IMODE(profile.stat().st_mode), 0o600)
                    value = profile.read_text(encoding="ascii").strip()
                    self.assertTrue(value.startswith("file-db:"))
                    self.assertTrue(Path(value[len("file-db:"):]).is_relative_to(private_root))
                    for variable in ("DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS"):
                        address = environment[variable]
                        self.assertTrue(address.startswith("unix:path="))
                        bus = Path(address[len("unix:path="):])
                        self.assertTrue(bus.is_relative_to(private_root))
                        self.assertFalse(bus.exists())
                self.assertEqual(private_root.parent, Path("/tmp"))
            self.assertFalse(private_root.exists(), "Private host workspace leaked")
        self.assertEqual(snapshot(self.target), before)

    def test_host_mandatory_profile_blocks_before_any_process(self):
        uid = gnome_dconf._host_uid()
        forbidden = Path("/run/dconf/user") / str(uid)
        real_lstat = Path.lstat
        marker = self.database.lstat()

        def lstat_with_mandatory_profile(path, *args, **kwargs):
            return marker if path == forbidden else real_lstat(path, *args, **kwargs)

        with mock.patch.object(Path, "lstat", new=lstat_with_mandatory_profile), \
                mock.patch.object(gnome_dconf.subprocess, "Popen") as launch:
            self.reject(pattern="mandatory host dconf profile")
            launch.assert_not_called()

    def test_changed_host_credentials_block_before_any_process(self):
        with gnome_dconf._workspace() as workspace:
            with mock.patch.object(gnome_dconf, "_host_uid", return_value=workspace.uid + 1), \
                    mock.patch.object(gnome_dconf.subprocess, "Popen") as launch:
                self.reject(pattern="credentials changed", operation=lambda: workspace.dump(self.fixture))
                launch.assert_not_called()

    def test_relative_profile_or_writing_operation_cannot_start(self):
        with gnome_dconf._workspace() as workspace:
            with mock.patch.object(gnome_dconf.subprocess, "Popen") as launch:
                for arguments, profile in ((("dump", "/"), Path("relative-profile")),
                                           (("write", "/key", "2"), self.database)):
                    with self.subTest(arguments=arguments):
                        self.reject(operation=lambda: workspace.run(arguments, profile),
                                    pattern="Unsupported offline")
                launch.assert_not_called()


class HostCommandFailureTests(OfflineBoundary):
    def cleanup_child(self, child):
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        for stream in (child.stdout, child.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def scripted_failure(self, program, pattern, operation=None, waited_after_eof=False):
        children = []

        def launch(arguments, **options):
            child = REAL_POPEN([sys.executable, "-I", "-c", program], **options)
            child.wait = mock.Mock(wraps=child.wait)
            children.append(child)
            self.addCleanup(self.cleanup_child, child)
            return child

        with mock.patch.object(gnome_dconf.subprocess, "Popen", side_effect=launch):
            error = self.reject(pattern=pattern, operation=operation)
        self.assertEqual(len(children), 1)
        child = children[0]
        if waited_after_eof:
            self.assertTrue(any("timeout" in call.kwargs for call in child.wait.call_args_list),
                            "The EOF case did not reach the timed process wait")
        self.assertIsNotNone(child.poll(), "Failed host command was not reaped")
        self.assertTrue(child.stdout.closed)
        self.assertTrue(child.stderr.closed)
        return error

    def test_timeout_with_open_pipes_kills_and_reaps_the_child(self):
        with mock.patch.object(gnome_dconf, "_COMMAND_TIMEOUT", 0.2):
            self.scripted_failure("import time; time.sleep(60)", "timed out")

    def test_timeout_after_pipe_eof_also_kills_and_reaps_the_child(self):
        with mock.patch.object(gnome_dconf, "_COMMAND_TIMEOUT", 0.5):
            self.scripted_failure("import os,time; os.close(1); os.close(2); time.sleep(60)", "timed out",
                                  waited_after_eof=True)

    def test_stderr_is_fatal_even_when_the_child_returns_success(self):
        error = self.scripted_failure("import os; os.write(2, b'private-setting-do-not-echo')", "diagnostics")
        self.assertNotIn("private-setting-do-not-echo", str(error))

    def test_nonzero_exit_is_fatal_without_output(self):
        self.scripted_failure("import sys; sys.exit(7)", "operation failed")

    def test_oversized_stdout_is_bounded_and_the_child_is_reaped(self):
        with mock.patch.object(gnome_dconf, "_MAX_TEXT", 4096):
            self.scripted_failure("import os; os.write(1, b'x' * 8192)", "Oversized host dconf output")

    def test_compile_cannot_emit_unexpected_stdout(self):
        self.scripted_failure("import os; os.write(1, b'unexpected')", "compiler emitted unexpected output",
                              operation=lambda: gnome_dconf.scale_database(None))

    def test_inheritable_parent_file_descriptor_is_closed_in_the_child(self):
        with self.database.open("rb") as source:
            inherited = fcntl.fcntl(source.fileno(), fcntl.F_DUPFD, 128)
        self.addCleanup(os.close, inherited)
        os.set_inheritable(inherited, True)
        program = (f"import os\ntry:\n os.fstat({inherited})\nexcept OSError:\n print('closed')\n"
                   "else:\n print('inherited')\n")
        children = []

        def launch(arguments, **options):
            child = REAL_POPEN([sys.executable, "-I", "-c", program], **options)
            children.append(child)
            self.addCleanup(self.cleanup_child, child)
            return child

        with gnome_dconf._workspace() as workspace:
            profile = workspace.directory() / "profile"
            profile.write_text("file-db:/nonexistent/isolated-database\n", encoding="ascii")
            with mock.patch.object(gnome_dconf.subprocess, "Popen", side_effect=launch):
                self.assertEqual(workspace.run(("dump", "/"), profile), b"closed\n")
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())
        self.assertTrue(children[0].stdout.closed and children[0].stderr.closed)


if __name__ == "__main__":
    unittest.main()
