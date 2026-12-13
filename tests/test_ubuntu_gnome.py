# SPDX-License-Identifier: GPL-3.0-only
"""Ubuntu GNOME assembly against an independent, entirely offline rootfs.

The target ELF files contain program headers and dependency names, not runnable
code. Only host GLib, gsettings and offline dconf operations may execute here.
Numeric owners are recorded in memory so running the suite never requires root.
"""
from collections.abc import MutableMapping
import hashlib
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import desktop_profile
import install_dpkg_desktop as desktop
import release_manifest


SCHEMAS = "/usr/share/glib-2.0/schemas"
SCHEMA_FILE = SCHEMAS + "/org.example.synthetic.gschema.xml"
INTERPRETER = "/lib/ld-linux-aarch64.so.1"
GNOME_PROGRAMS = ("/usr/bin/gnome-session", "/usr/bin/gnome-shell", "/usr/sbin/gdm3")
# Ubuntu's GNOME 51 shell ships these absolute private library directories.
GNOME_SHELL_RUNPATH_DIRS = ("/usr/lib/aarch64-linux-gnu/mutter-51", "/usr/lib/gnome-shell")
KEY_PROGRAMS = ("/usr/bin/busctl", "/usr/bin/wpctl")
SLEEP_TARGETS = ("sleep", "suspend", "hibernate", "hybrid-sleep", "suspend-then-hibernate")
SENSOR_ROOT = "/usr/share/qcom/sm8250/xiaomi/psyche/sensors"
COLLECTIONS_ALIAS = ("import _collections_abc\nimport sys as _sys\n\n"
                     "_sys.modules['collections.abc'] = _collections_abc\n"
                     "abc = _collections_abc\n")

# Deliberately independent of the shipped override: removing a real schema/key
# must fail rather than teaching the fixture whatever the implementation asks for.
SCHEMA_XML = """<schemalist>
  <enum id="org.example.PowerAction">
    <value nick="blank" value="0"/><value nick="suspend" value="1"/>
    <value nick="shutdown" value="2"/><value nick="hibernate" value="3"/>
    <value nick="interactive" value="4"/><value nick="nothing" value="5"/>
    <value nick="logout" value="6"/>
  </enum>
  <enum id="org.example.PowerButtonAction">
    <value nick="nothing" value="0"/><value nick="suspend" value="1"/>
    <value nick="hibernate" value="2"/><value nick="interactive" value="3"/>
  </enum>
  <schema id="org.gnome.desktop.a11y.applications" path="/org/gnome/desktop/a11y/applications/">
    <key name="screen-keyboard-enabled" type="b"><default>false</default></key>
  </schema>
  <schema id="org.gnome.desktop.interface" path="/org/gnome/desktop/interface/">
    <key name="scaling-factor" type="u"><default>0</default></key>
  </schema>
  <schema id="org.gnome.desktop.session" path="/org/gnome/desktop/session/">
    <key name="idle-delay" type="u"><default>300</default></key>
  </schema>
  <schema id="org.gnome.desktop.screensaver" path="/org/gnome/desktop/screensaver/">
    <key name="lock-enabled" type="b"><default>true</default></key>
    <key name="ubuntu-lock-on-suspend" type="b"><default>true</default></key>
  </schema>
  <schema id="org.gnome.settings-daemon.plugins.power" path="/org/gnome/settings-daemon/plugins/power/">
    <key name="idle-dim" type="b"><default>true</default></key>
    <key name="sleep-inactive-ac-timeout" type="i"><default>900</default></key>
    <key name="sleep-inactive-battery-timeout" type="i"><default>900</default></key>
    <key name="sleep-inactive-ac-type" enum="org.example.PowerAction"><default>'suspend'</default></key>
    <key name="sleep-inactive-battery-type" enum="org.example.PowerAction"><default>'suspend'</default></key>
    <key name="power-button-action" enum="org.example.PowerButtonAction"><default>'suspend'</default></key>
  </schema>
  <schema id="org.gnome.settings-daemon.peripherals.touchscreen" path="/org/gnome/settings-daemon/peripherals/touchscreen/">
    <key name="orientation-lock" type="b"><default>false</default></key>
  </schema>
  <schema id="org.gnome.settings-daemon.plugins.media-keys" path="/org/gnome/settings-daemon/plugins/media-keys/">
    <key name="volume-up" type="as"><default>['']</default></key>
    <key name="volume-down" type="as"><default>['']</default></key>
    <key name="volume-mute" type="as"><default>['']</default></key>
    <key name="volume-up-static" type="as"><default>['XF86AudioRaiseVolume']</default></key>
    <key name="volume-down-static" type="as"><default>['XF86AudioLowerVolume']</default></key>
    <key name="volume-mute-static" type="as"><default>['XF86AudioMute']</default></key>
  </schema>
</schemalist>
"""


def arm64_elf(needed=(), interpreter=None, machine=183, *, runpath=None):
    """Construct ELF64 metadata for offline inspection; never execute this data."""
    strings = bytearray(b"\0")
    needed_offsets = []
    for library in needed:
        needed_offsets.append(len(strings))
        strings.extend(library.encode("ascii") + b"\0")
    runpath_entries = []
    if runpath is not None:
        runpath_entries.append((29, len(strings)))
        strings.extend(runpath.encode("ascii") + b"\0")
    phnum = 2 + (interpreter is not None)
    payload = 64 + 56 * phnum
    address = 0x400000
    dynamic = b"".join(struct.pack("<qQ", tag, value) for tag, value in (
        *((1, offset) for offset in needed_offsets), *runpath_entries,
        (5, address + payload), (10, len(strings)), (0, 0)))
    dynamic_offset = payload + len(strings)
    interp_offset = dynamic_offset + len(dynamic)
    interp = interpreter.encode("ascii") + b"\0" if interpreter is not None else b""
    size = interp_offset + len(interp)
    header = struct.pack("<16sHHIQQQIHHHHHH", b"\x7fELF\x02\x01\x01" + b"\0" * 9,
                         3, machine, 1, 0, 64, 0, 0, 64, 56, phnum, 0, 0, 0)
    segments = [(1, 5, 0, address, address, size, size, 4096),
                (2, 4, dynamic_offset, address + dynamic_offset, address + dynamic_offset,
                 len(dynamic), len(dynamic), 8)]
    if interpreter is not None:
        segments.append((3, 4, interp_offset, address + interp_offset,
                         address + interp_offset, len(interp), len(interp), 1))
    return (header + b"".join(struct.pack("<IIQQQQQQ", *segment) for segment in segments)
            + strings + dynamic + interp)


def python_builtin_elf(modules=("_posixsubprocess", "fcntl", "select", "math"), *, relocation=None):
    """Construct a non-PIE interpreter with a mapped, terminated CPython inittab."""
    address = 0x400000
    data = bytearray(64 + 3 * 56)

    def append(value, alignment=1):
        data.extend(b"\0" * (-len(data) % alignment))
        offset = len(data)
        data.extend(value)
        return offset

    interp = INTERPRETER.encode() + b"\0"
    interp_offset = append(interp)
    strings = bytearray(b"\0libc.so.6\0")
    symbol_names = ["PyImport_Inittab", *("PyInit_" + name for name in modules)]
    name_offsets = []
    for name in symbol_names:
        name_offsets.append(len(strings))
        strings.extend(name.encode() + b"\0")
    strings_offset = append(strings)
    code_offset = append(b"\0" * (4 * len(modules)), 4)
    module_names = [append(name.encode() + b"\0") for name in modules]
    table = b"".join(struct.pack("<QQ", address + name, address + code_offset + index * 4)
                     for index, name in enumerate(module_names)) + b"\0" * 16
    table_offset = append(table, 8)
    pointer_offset = append(struct.pack("<Q", address + table_offset), 8)
    symbols = bytearray(24)
    symbols.extend(struct.pack("<IBBHQQ", name_offsets[0], 0x11, 0, 4, address + pointer_offset, 8))
    for index, name in enumerate(name_offsets[1:]):
        symbols.extend(struct.pack("<IBBHQQ", name, 0x12, 0, 1, address + code_offset + index * 4, 4))
    symbols_offset = append(symbols, 8)
    relocation_tags = []
    if relocation is not None:
        target = {"pointer": pointer_offset, "table": table_offset, "code": code_offset,
                  "strings": strings_offset, "symbols": symbols_offset}.get(relocation, len(data))
        if relocation == "unrelated":
            append(b"\0" * 8)
        relocation_offset = append(struct.pack("<QQq", address + target, 1027, 0), 8)
        relocation_tags = [(7, address + relocation_offset), (8, 24), (9, 24)]
    dynamic = b"".join(struct.pack("<qQ", tag, value) for tag, value in (
        (1, 1), (5, address + strings_offset), (10, len(strings)),
        (6, address + symbols_offset), (11, 24), *relocation_tags, (0, 0)))
    dynamic_offset = append(dynamic, 8)
    sections_offset = append(b"\0" * (5 * 64), 8)
    sections = ((0,) * 10,
                (0, 1, 6, address + code_offset, code_offset, 4 * len(modules), 0, 0, 4, 0),
                (0, 3, 2, address + strings_offset, strings_offset, len(strings), 0, 0, 1, 0),
                (0, 11, 2, address + symbols_offset, symbols_offset, len(symbols), 2, 1, 8, 24),
                (0, 1, 3, address + table_offset, table_offset, len(table) + 8, 0, 0, 8, 0))
    for index, section in enumerate(sections):
        struct.pack_into("<IIQQQQIIQQ", data, sections_offset + index * 64, *section)
    struct.pack_into("<16sHHIQQQIHHHHHH", data, 0, b"\x7fELF\x02\x01\x01" + b"\0" * 9,
                     2, 183, 1, 0, 64, sections_offset, 0, 64, 56, 3, 64, 5, 0)
    for index, segment in enumerate((
            (1, 5, 0, address, address, len(data), len(data), 4096),
            (2, 4, dynamic_offset, address + dynamic_offset, address + dynamic_offset,
             len(dynamic), len(dynamic), 8),
            (3, 4, interp_offset, address + interp_offset, address + interp_offset,
             len(interp), len(interp), 1))):
        struct.pack_into("<IIQQQQQQ", data, 64 + index * 56, *segment)
    return bytes(data)


class PythonBuiltinTests(unittest.TestCase):
    modules = ("_posixsubprocess", "fcntl", "select", "math")

    def verify(self, data):
        return desktop.python_builtin_modules(data, "/usr/bin/python3.14", self.modules)

    def test_defined_functions_must_match_the_registered_module_names(self):
        self.assertEqual(self.verify(python_builtin_elf()), set(self.modules))

    def test_strings_and_unregistered_init_functions_do_not_prove_builtins(self):
        strings = b"\0".join(("PyInit_" + name).encode() for name in self.modules)
        for data in (arm64_elf(("libc.so.6",), INTERPRETER) + strings,
                     python_builtin_elf(("_posixsubprocess", "fcntl", "select"))):
            with self.subTest(size=len(data)), self.assertRaises(ValueError):
                self.verify(data)

    def test_loader_relocations_cannot_overwrite_builtin_evidence(self):
        self.assertEqual(self.verify(python_builtin_elf(relocation="unrelated")), set(self.modules))
        for target in ("pointer", "table", "code", "strings", "symbols"):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "Relocation can overwrite"):
                self.verify(python_builtin_elf(relocation=target))
        data = bytearray(python_builtin_elf(relocation="unrelated"))
        dynamic = struct.unpack_from("<Q", data, 64 + 56 + 8)[0]
        for label, offset, value in (("REL", dynamic + 5 * 16, 17),
                                     ("RELR", dynamic + 5 * 16, 36),
                                     ("bad RELA entry size", dynamic + 7 * 16 + 8, 8)):
            malformed = bytearray(data)
            struct.pack_into("<Q", malformed, offset, value)
            with self.subTest(fault=label), self.assertRaises(ValueError):
                self.verify(bytes(malformed))

    def test_invalid_builtin_evidence_fails_closed(self):
        original = python_builtin_elf()
        header = struct.unpack_from("<16sHHIQQQIHHHHHH", original)
        sections_offset = header[6]
        sections = [struct.unpack_from("<IIQQQQIIQQ", original, sections_offset + index * 64)
                    for index in range(header[12])]
        symbols = sections[3][4]
        table = sections[4][4]
        pointer = table + 16 * (len(self.modules) + 1)
        address = 0x400000
        function = address + sections[1][4]
        faults = (
            ("PIE", "<H", 16, 3),
            ("wrong architecture", "<H", 18, 62),
            ("truncated sections", "<Q", 40, len(original) - 1),
            ("no dynamic symbols", "<I", sections_offset + 3 * 64 + 4, 2),
            ("bad symbol size", "<Q", sections_offset + 3 * 64 + 56, 8),
            ("symbols outside file", "<Q", sections_offset + 3 * 64 + 24, len(original)),
            ("invalid strings link", "<I", sections_offset + 3 * 64 + 40, 99),
            ("bad dynamic symtab", "<Q", struct.unpack_from("<Q", original, 64 + 56 + 8)[0] + 3 * 16 + 8, 0),
            ("bad symbol name", "<I", symbols + 48, sections[2][5]),
            ("undefined function", "<H", symbols + 48 + 6, 0),
            ("object instead of function", "<B", symbols + 48 + 4, 0x11),
            ("local function", "<B", symbols + 48 + 4, 0x02),
            ("hidden function", "<B", symbols + 48 + 5, 2),
            ("nonexecutable section", "<Q", sections_offset + 64 + 8, 2),
            ("nonexecutable segment", "<I", 64 + 4, 4),
            ("function outside file", "<Q", symbols + 48 + 8, address + len(original)),
            ("invalid inittab object size", "<Q", symbols + 24 + 16, 16),
            ("unmapped inittab", "<Q", pointer, 0),
            ("early terminator", "<Q", table, 0),
            ("unregistered functions", "<QQ", table, 0, 0),
            ("wrong initializer", "<Q", table + 8, function + 4),
            ("duplicate module name", "<Q", table + 16, struct.unpack_from("<Q", original, table)[0]),
            ("aliased functions", "<Q", symbols + 72 + 8, function),
            ("unmapped module name", "<Q", table, address + len(original)),
            ("unterminated registration", "<QQ", table + 16 * len(self.modules), address + 1, 0),
        )
        for label, format_string, offset, *values in faults:
            data = bytearray(original)
            struct.pack_into(format_string, data, offset, *values)
            with self.subTest(fault=label), self.assertRaises(ValueError):
                self.verify(bytes(data))


class PythonCollectionsAliasTests(unittest.TestCase):
    def test_direct_alias_allows_comments_and_unrelated_module_reads(self):
        source = ('"""Synthetic collections package."""\n' + COLLECTIONS_ALIAS.replace(
            "\n\n", "\n# Register the same implementation in both namespaces.\n") +
            "class Mapping(_collections_abc.Mapping):\n    pass\n" +
            "limit = _sys.maxsize\n")
        desktop.check_python_collections_abc_alias(source.encode(), "collections/__init__.py")

    def test_alias_must_import_register_and_expose_the_same_module_unconditionally(self):
        registration = "_sys.modules['collections.abc'] = _collections_abc\n"
        exposure = "abc = _collections_abc\n"
        nested = "".join("    " + line for line in COLLECTIONS_ALIAS.splitlines(keepends=True))
        faults = {
            "comments": "".join("# " + line for line in COLLECTIONS_ALIAS.splitlines(keepends=True)),
            "string": repr(COLLECTIONS_ALIAS),
            "conditional": "if False:\n" + nested,
            "function": "def unused():\n" + nested,
            "missing implementation import": COLLECTIONS_ALIAS.replace("import _collections_abc\n", ""),
            "wrong sys import": COLLECTIONS_ALIAS.replace("import sys as _sys", "import types as _sys"),
            "missing registration": COLLECTIONS_ALIAS.replace(registration, ""),
            "wrong registry key": COLLECTIONS_ALIAS.replace("'collections.abc'", "'collections.fake'"),
            "wrong registered module": COLLECTIONS_ALIAS.replace(registration, registration.replace(
                "= _collections_abc", "= object()")),
            "missing exposure": COLLECTIONS_ALIAS.replace(exposure, ""),
            "wrong exposed module": COLLECTIONS_ALIAS.replace(exposure, "abc = object()\n"),
            "syntax": COLLECTIONS_ALIAS + "abc = (\n",
            "invalid encoding": b"# coding: utf-8\n\xff",
        }
        for label, source in faults.items():
            with self.subTest(fault=label), self.assertRaisesRegex(ValueError, "collections.abc alias"):
                desktop.check_python_collections_abc_alias(source, "collections/__init__.py")

    def test_alias_bindings_and_registry_cannot_be_overwritten_or_removed(self):
        for source in ("_collections_abc = None", "_sys = None", "abc = None", "del abc",
                       "del _collections_abc", "del _sys.modules['collections.abc']",
                       "_sys.modules['collections.abc'] = object()",
                       "_sys.modules.update({'collections.abc': object()})",
                       "from types import abc", "import types as _collections_abc",
                       "def abc():\n    pass", "try:\n    pass\nexcept Exception as abc:\n    pass"):
            for placement in ("before", "after"):
                damaged = (source + "\n" + COLLECTIONS_ALIAS if placement == "before" else
                           COLLECTIONS_ALIAS + source + "\n")
                with self.subTest(source=source, placement=placement), self.assertRaises(ValueError):
                    desktop.check_python_collections_abc_alias(damaged, "collections/__init__.py")


class _Owners(MutableMapping):
    """Keep the path-based fixture API, but attach each owner to an inode."""
    def __init__(self, tree):
        self.tree = tree
        self.by_inode = {}
        self.paths = set()
        self.descriptors = {}

    def __getitem__(self, path):
        try:
            metadata = self.tree._path_metadata(path)
        except FileNotFoundError:
            raise KeyError(path) from None
        return self.by_inode[(metadata.st_dev, metadata.st_ino)]

    def set_descriptor(self, descriptor, owner):
        metadata = self.tree._real_fstat(descriptor)
        key = metadata.st_dev, metadata.st_ino
        if key not in self.descriptors:
            # Retain the inode until fixture cleanup so unlink/recreate cannot
            # inherit an old owner's entry through host inode-number reuse.
            self.descriptors[key] = os.dup(descriptor)
        previous = self.by_inode.get(key, (0, 0))
        self.by_inode[key] = tuple(old if new == -1 else new
                                   for old, new in zip(previous, owner))

    def __setitem__(self, path, owner):
        self.tree._path_metadata(path)
        descriptor = os.open(path, os.O_PATH | os.O_NOFOLLOW)
        try:
            self.set_descriptor(descriptor, owner)
        finally:
            os.close(descriptor)
        self.paths.add(Path(path))

    def __delitem__(self, path):
        metadata = self.tree._path_metadata(path)
        del self.by_inode[(metadata.st_dev, metadata.st_ino)]

    def __iter__(self):
        for path in self.paths:
            try:
                self[path]
            except (OSError, KeyError):
                continue
            yield path

    def __len__(self):
        return sum(1 for _ in self)

    def close(self):
        for descriptor in self.descriptors.values():
            os.close(descriptor)
        self.descriptors.clear()


class OwnedRoot(desktop.RootTree):
    """Exercise real paths and descriptors while simulating numeric ownership."""
    def __init__(self, root):
        super().__init__(root)
        self._real_stat = os.stat
        self._real_fstat = os.fstat
        self.owners = _Owners(self)

    def stat(self, path):
        metadata = super().stat(path)
        if metadata is None:
            return None
        information = self.os_stat(self.path(path))
        return metadata[0], information.st_uid, information.st_gid

    def _descriptor_path(self, descriptor):
        try:
            # An open unlinked inode remains usable, even without a pathname.
            return Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        except OSError:
            return None

    def _path_metadata(self, path):
        path = Path(path)
        resolved = Path(os.path.abspath(path.parent.resolve(strict=True) / path.name))
        if not resolved.is_relative_to(self.root):
            raise AssertionError("fixture ownership escaped the temporary root")
        return self._real_stat(path, follow_symlinks=False)

    def _owned_metadata(self, metadata):
        fields = list(metadata)
        fields[4:6] = self.owners.by_inode.get((metadata.st_dev, metadata.st_ino), (0, 0))
        attributes = {name: getattr(metadata, name) for name in dir(metadata)
                      if name.startswith("st_") and name not in ("st_uid", "st_gid")}
        return os.stat_result(fields, attributes)

    def chown(self, path, uid, gid):
        self.owners[path] = (uid, gid)

    def fchown(self, descriptor, uid, gid):
        self._real_fstat(descriptor)
        path = self._descriptor_path(descriptor)
        if path is None or not path.is_relative_to(self.root):
            raise AssertionError("fixture descriptor ownership escaped the temporary root")
        self.owners.set_descriptor(descriptor, (uid, gid))

    def fstat(self, descriptor):
        metadata = self._real_fstat(descriptor)
        path = self._descriptor_path(descriptor)
        if path is None or not path.is_relative_to(self.root):
            return metadata
        return self._owned_metadata(metadata)

    def os_stat(self, path, *, dir_fd=None, follow_symlinks=True):
        metadata = self._real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if isinstance(path, int):
            resolved = self._descriptor_path(path)
        else:
            resolved = Path(os.fsdecode(path))
            if not resolved.is_absolute() and dir_fd is not None:
                parent = self._descriptor_path(dir_fd)
                if parent is None:
                    return metadata
                resolved = parent / resolved
            if follow_symlinks:
                resolved = resolved.resolve(strict=True)
            else:
                resolved = Path(os.path.abspath(resolved.parent.resolve(strict=True) / resolved.name))
        if resolved is None or not resolved.is_relative_to(self.root):
            return metadata
        return self._owned_metadata(metadata)

    def settings_os(self):
        proxy = SimpleNamespace(**vars(os))
        proxy.stat = self.os_stat
        proxy.fstat = self.fstat
        proxy.fchown = self.fchown
        return proxy


class OwnedRootTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="psyche-owned-root-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tree = OwnedRoot(self.root)
        self.addCleanup(self.tree.owners.close)

    def test_path_and_descriptor_views_share_owners_and_preserve_stat_fields(self):
        path = self.root / "user"
        path.write_bytes(b"database")
        original = path.stat()
        directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, directory)
        with path.open("rb") as source:
            self.assertEqual(self.tree.stat("/user")[1:], (0, 0))
            self.assertEqual((self.tree.fstat(source.fileno()).st_uid,
                              self.tree.fstat(source.fileno()).st_gid), (0, 0))
            self.tree.owners[path] = (1200, 1300)
            views = (self.tree.os_stat(path), self.tree.fstat(source.fileno()),
                     self.tree.os_stat("user", dir_fd=directory, follow_symlinks=False),
                     self.tree.os_stat(source.fileno()))
            expected = list(original)
            expected[4:6] = (1200, 1300)
            for metadata in views:
                self.assertIsInstance(metadata, os.stat_result)
                self.assertEqual(tuple(metadata), tuple(expected))
                self.assertEqual(metadata.st_mtime_ns, original.st_mtime_ns)
            self.tree.fchown(source.fileno(), -1, 1400)
            self.assertEqual(self.tree.owners[path], (1200, 1400))
            self.assertEqual(self.tree.stat("/user")[1:], (1200, 1400))
        self.assertEqual(path.stat(), original)

    def test_replace_keeps_source_owner_and_the_open_old_inode(self):
        destination = self.root / "user"
        temporary = self.root / ".user.tmp"
        destination.write_bytes(b"old")
        temporary.write_bytes(b"new")
        self.tree.owners[destination] = (1200, 1300)
        directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, directory)
        with destination.open("rb") as old, temporary.open("rb") as new:
            self.tree.fchown(new.fileno(), 1400, 1500)
            inode = os.fstat(new.fileno()).st_ino
            os.replace(temporary.name, destination.name, src_dir_fd=directory,
                       dst_dir_fd=directory)
            self.assertEqual(self.tree.stat("/user")[1:], (1400, 1500))
            metadata = self.tree.os_stat("user", dir_fd=directory, follow_symlinks=False)
            self.assertEqual((metadata.st_uid, metadata.st_gid, metadata.st_ino),
                             (1400, 1500, inode))
            self.assertEqual(self.tree.owners[destination], (1400, 1500))
            self.assertEqual(self.tree.fstat(new.fileno()).st_uid, 1400)
            self.assertEqual(self.tree.fstat(old.fileno()).st_uid, 1200)
            self.assertEqual(self.tree.fstat(old.fileno()).st_nlink, 0)
            self.tree.fchown(old.fileno(), 1600, 1700)
            self.assertEqual(self.tree.fstat(old.fileno()).st_uid, 1600)
            self.assertEqual(self.tree.stat("/user")[1:], (1400, 1500))
        self.assertFalse(temporary.exists())

    def test_hardlinks_share_owners_and_recreated_paths_start_with_default_owner(self):
        original = self.root / "original"
        alias = self.root / "alias"
        original.write_bytes(b"shared")
        os.link(original, alias)
        self.tree.chown(original, 1200, 1300)
        self.assertEqual(self.tree.stat("/alias")[1:], (1200, 1300))
        self.assertEqual(self.tree.os_stat(alias).st_nlink, 2)
        original.unlink()
        original.write_bytes(b"replacement")
        self.assertEqual(self.tree.stat("/original")[1:], (0, 0))
        self.assertEqual(self.tree.stat("/alias")[1:], (1200, 1300))

    def test_nofollow_stat_keeps_symlink_ownership_separate(self):
        target = self.root / "target"
        link = self.root / "link"
        target.write_bytes(b"data")
        link.symlink_to(target.name)
        self.tree.chown(target, 1200, 1300)
        self.tree.owners[link] = (1400, 1500)
        self.assertEqual(self.tree.os_stat(link).st_uid, 1200)
        information = self.tree.os_stat(link, follow_symlinks=False)
        self.assertTrue(stat.S_ISLNK(information.st_mode))
        self.assertEqual(information.st_uid, 1400)
        self.assertEqual(self.tree.stat("/link")[1:], (1200, 1300))

    def test_outside_and_closed_descriptors_do_not_gain_fixture_ownership(self):
        with tempfile.TemporaryDirectory(prefix="psyche-outside-owned-root-") as temporary:
            outside = Path(temporary) / "outside"
            outside.write_bytes(b"outside")
            escape = self.root / "escape"
            escape.symlink_to(temporary, target_is_directory=True)
            with outside.open("rb") as source:
                self.assertEqual(self.tree.fstat(source.fileno()), os.fstat(source.fileno()))
                self.assertEqual(self.tree.os_stat(outside), outside.stat())
                with self.assertRaisesRegex(AssertionError, "escaped"):
                    self.tree.fchown(source.fileno(), 1200, 1300)
                for path in (outside, escape / outside.name):
                    with self.subTest(path=path), self.assertRaisesRegex(AssertionError, "escaped"):
                        self.tree.chown(path, 1200, 1300)
            parent = self.root / ".."
            self.assertEqual(self.tree.os_stat(parent, follow_symlinks=False),
                             os.stat(parent, follow_symlinks=False))
            with self.assertRaisesRegex(AssertionError, "escaped"):
                self.tree.chown(parent, 1200, 1300)
            descriptor = os.open(outside, os.O_RDONLY)
            os.close(descriptor)
            with self.assertRaises(OSError):
                self.tree.fstat(descriptor)
            with self.assertRaises(OSError):
                self.tree.fchown(descriptor, 1200, 1300)


def dconf_database():
    """Compile independent input with a scale override and unrelated typed keys."""
    command = shutil.which("dconf")
    if command is None:
        raise unittest.SkipTest("host dconf is required for offline migration")
    with tempfile.TemporaryDirectory(prefix="psyche-dconf-input-") as temporary:
        directory = Path(temporary)
        source = directory / "keyfiles"
        source.mkdir()
        (source / "settings").write_text(
            "[org/gnome/desktop/interface]\nscaling-factor=uint32 1\n\n"
            "[org/example/offline]\nlabel='keep me'\n"
            "counter=uint64 1099511627776\nitems=['one', 'two']\n")
        output = directory / "database"
        subprocess.run([command, "compile", str(output), str(source)],
                       env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8",
                            "HOME": temporary}, capture_output=True, check=True)
        return output.read_bytes()


class GnomeUserSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="psyche-user-settings-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tree = OwnedRoot(self.root)
        self.addCleanup(self.tree.owners.close)
        self.settings = desktop.gnome_user_settings
        self.account = desktop.desktop_account({"PSYCHE_DESKTOP_USER": "tablet",
                                                "PSYCHE_DESKTOP_UID": "1200",
                                                "PSYCHE_DESKTOP_GID": "1300"})
        self.home = self.root / "home/tablet"
        self.home.mkdir(parents=True)
        (self.home / ".config").mkdir()
        for path in (self.home, self.home / ".config"):
            path.chmod(0o755)
            self.tree.owners[path] = (1200, 1300)
        self.database = self.home / ".config/dconf/user"
        patcher = mock.patch.object(self.settings, "os", self.tree.settings_os())
        patcher.start()
        self.addCleanup(patcher.stop)

    def preflight(self, account=None):
        return self.settings.preflight(self.tree.read, self.tree.stat, self.tree.link,
                                       self.tree.children, account or self.account)

    def audit(self):
        return self.settings.audit(self.tree.read, self.tree.stat, self.tree.link,
                                   self.tree.children, self.account)

    def seed_database(self, mode=0o600):
        data = dconf_database()
        self.database.parent.mkdir(mode=0o700)
        self.database.parent.chmod(0o700)
        self.database.write_bytes(data)
        self.database.chmod(mode)
        for path in (self.database.parent, self.database):
            self.tree.owners[path] = (1200, 1300)
        return data

    @unittest.skipUnless(shutil.which("dconf"), "host dconf is required for offline migration")
    def test_new_database_keeps_custom_owners_and_reinstall_is_unchanged(self):
        layout = self.home / ".config/monitors.xml"
        layout.write_bytes(b'<monitors version="2"><configuration/></monitors>\n')
        layout.chmod(0o600)
        self.tree.owners[layout] = (1200, 1300)
        original_layout = layout.read_bytes()
        plan = self.preflight()
        self.assertTrue(plan.changed)
        self.assertIsNone(plan.old_database)
        self.assertIsNone(plan.old_database_mode)
        self.settings.apply(self.root, plan)
        self.assertEqual(self.audit()[self.settings.SCALING_KEY], "uint32 2")
        self.assertEqual(self.tree.stat("/home/tablet/.config/dconf"), (0o700, 1200, 1300))
        self.assertEqual(self.tree.stat("/home/tablet/.config/dconf/user"), (0o600, 1200, 1300))
        before = self.database.stat(), self.database.read_bytes()
        repeat = self.preflight()
        self.assertFalse(repeat.changed)
        self.settings.apply(self.root, repeat)
        self.assertEqual((self.database.stat(), self.database.read_bytes()), before)
        self.assertEqual(layout.read_bytes(), original_layout)
        self.assertEqual(tuple(path.name for path in self.database.parent.iterdir()), ("user",))

    def test_existing_database_migrates_with_exact_backup_and_non_target_payloads(self):
        self.check_existing_database_migration(0o600)

    def test_existing_0644_database_migrates_with_exact_backup_and_non_target_payloads(self):
        self.check_existing_database_migration(0o644)

    def check_existing_database_migration(self, mode):
        original = self.seed_database(mode)
        raw_before = self.settings.gnome_dconf.raw_values(original)
        plan = self.preflight()
        self.assertEqual(plan.backup_name, "user.backup-" + hashlib.sha256(original).hexdigest())
        self.assertEqual(plan.old_database_mode, mode)
        inode_before = self.database.stat().st_ino
        self.settings.apply(self.root, plan)
        values = self.audit()
        self.assertEqual(values[self.settings.SCALING_KEY], "uint32 2")
        raw_after = self.settings.gnome_dconf.raw_values(self.database.read_bytes())
        self.assertEqual({key: value for key, value in raw_after.items()
                          if key != self.settings.SCALING_KEY},
                         {key: value for key, value in raw_before.items()
                          if key != self.settings.SCALING_KEY})
        self.assertNotEqual(self.database.stat().st_ino, inode_before)
        backup = self.database.parent / plan.backup_name
        self.assertEqual(backup.read_bytes(), original)
        for name in ("user", plan.backup_name):
            self.assertEqual(self.tree.stat("/home/tablet/.config/dconf/" + name),
                             (0o600, 1200, 1300))
        before = {path.name: (path.stat(), path.read_bytes())
                  for path in self.database.parent.iterdir()}
        repeat = self.preflight()
        self.assertFalse(repeat.changed)
        self.settings.apply(self.root, repeat)
        self.assertEqual({path.name: (path.stat(), path.read_bytes())
                          for path in self.database.parent.iterdir()}, before)

    def test_typed_scale_0644_database_is_unchanged_without_backup_or_writes(self):
        scaled = self.settings.gnome_dconf.scale_database(self.seed_database(0o644))
        self.database.write_bytes(scaled)
        self.assertEqual(self.audit()[self.settings.SCALING_KEY], "uint32 2")
        before = self.database.stat()
        plan = self.preflight()
        self.assertFalse(plan.changed)
        self.assertEqual(plan.old_database_mode, 0o644)
        self.assertIsNone(plan.backup_name)
        with mock.patch.object(self.settings, "_write_new_at") as write, \
                mock.patch.object(self.settings.os, "replace") as replace:
            self.settings.apply(self.root, plan)
        write.assert_not_called()
        replace.assert_not_called()
        after = self.database.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns, after.st_ctime_ns, after.st_mode),
                         (before.st_ino, before.st_mtime_ns, before.st_ctime_ns, before.st_mode))
        self.assertEqual(self.database.read_bytes(), scaled)
        self.assertEqual(tuple(path.name for path in self.database.parent.iterdir()), ("user",))

    def test_commit_rejects_both_mode_changes_after_preflight_including_unchanged_plans(self):
        original = self.seed_database()
        scaled = self.settings.gnome_dconf.scale_database(original)
        for contents in (original, scaled):
            for initial, changed in ((0o600, 0o644), (0o644, 0o600)):
                with self.subTest(typed2=contents == scaled, initial=oct(initial)):
                    self.database.write_bytes(contents)
                    self.database.chmod(initial)
                    plan = self.preflight()
                    self.assertEqual(plan.old_database_mode, initial)
                    self.database.chmod(changed)
                    before = self.database.stat()
                    with mock.patch.object(self.settings, "_write_new_at") as write, \
                            mock.patch.object(self.settings.os, "replace") as replace:
                        with self.assertRaisesRegex(ValueError, "owner, mode or link count"):
                            self.settings.apply(self.root, plan)
                    write.assert_not_called()
                    replace.assert_not_called()
                    self.assertEqual(self.database.stat(), before)
                    self.assertEqual(self.database.read_bytes(), contents)
                    self.assertEqual(tuple(path.name for path in self.database.parent.iterdir()), ("user",))

    def test_commit_rechecks_mode_after_temporary_write_and_after_final_stat(self):
        original = self.seed_database()
        real_write = self.settings._write_new_at
        real_stat = self.settings.os.stat
        for stage in ("temporary-write", "final-stat"):
            for initial, changed in ((0o600, 0o644), (0o644, 0o600)):
                with self.subTest(stage=stage, initial=oct(initial)):
                    self.database.chmod(initial)
                    plan = self.preflight()
                    before = self.database.stat()
                    mutations = []

                    def write_then_change_mode(directory, name, *args):
                        result = real_write(directory, name, *args)
                        if stage == "temporary-write" and name.startswith(".user.tmp-"):
                            self.database.chmod(changed)
                            mutations.append(name)
                        return result

                    def stat_then_change_mode(path, *args, **kwargs):
                        result = real_stat(path, *args, **kwargs)
                        if stage == "final-stat" and path == "user" and kwargs.get("dir_fd") is not None:
                            self.database.chmod(changed)
                            mutations.append(path)
                        return result

                    with mock.patch.object(self.settings, "_write_new_at", side_effect=write_then_change_mode), \
                            mock.patch.object(self.settings.os, "stat", side_effect=stat_then_change_mode), \
                            mock.patch.object(self.settings.os, "replace") as replace:
                        with self.assertRaisesRegex(ValueError, "metadata|owner, mode or link count"):
                            self.settings.apply(self.root, plan)
                    self.assertEqual(len(mutations), 1)
                    replace.assert_not_called()
                    after = self.database.stat()
                    self.assertEqual((after.st_ino, after.st_mtime_ns),
                                     (before.st_ino, before.st_mtime_ns))
                    self.assertEqual(stat.S_IMODE(after.st_mode), changed)
                    self.assertEqual(self.database.read_bytes(), original)
                    backup = self.database.parent / plan.backup_name
                    self.assertEqual(backup.read_bytes(), original)
                    self.assertEqual(self.tree.stat("/home/tablet/.config/dconf/" + plan.backup_name),
                                     (0o600, 1200, 1300))
                    self.assertEqual({path.name for path in self.database.parent.iterdir()},
                                     {"user", plan.backup_name})

    def test_commit_rechecks_actual_owner_after_preflight(self):
        original = self.seed_database()
        plan = self.preflight()
        self.tree.chown(self.database, 1400, 1500)
        with self.assertRaisesRegex(ValueError, "owner, mode or link count"):
            self.settings.apply(self.root, plan)
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(tuple(path.name for path in self.database.parent.iterdir()), ("user",))

    def test_replace_and_unlink_failures_preserve_original_error_and_close_directories(self):
        original = self.seed_database()
        plan = self.preflight()
        live_directories = set()
        final_directories = []
        replace_error = OSError("injected replace failure")
        unlink_error = OSError("injected temporary unlink failure")

        def open_descriptor(*args, **kwargs):
            descriptor = os.open(*args, **kwargs)
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                live_directories.add(descriptor)
            return descriptor

        def duplicate_descriptor(descriptor):
            duplicate = os.dup(descriptor)
            if descriptor in live_directories:
                live_directories.add(duplicate)
            return duplicate

        def close_descriptor(descriptor):
            os.close(descriptor)
            live_directories.discard(descriptor)

        def fail_replace(*args, **kwargs):
            final_directories.extend(live_directories)
            raise replace_error

        with mock.patch.object(self.settings.os, "open", side_effect=open_descriptor), \
                mock.patch.object(self.settings.os, "dup", side_effect=duplicate_descriptor), \
                mock.patch.object(self.settings.os, "close", side_effect=close_descriptor), \
                mock.patch.object(self.settings.os, "replace", side_effect=fail_replace), \
                mock.patch.object(self.settings.os, "unlink", side_effect=unlink_error) as unlink:
            with self.assertRaises(OSError) as failure:
                self.settings.apply(self.root, plan)
        self.assertIs(failure.exception, replace_error)
        self.assertIn("injected temporary unlink failure", "\n".join(failure.exception.__notes__))
        self.assertEqual(len(final_directories), 3)
        self.assertEqual(live_directories, set())
        for descriptor in final_directories:
            with self.subTest(descriptor=descriptor), self.assertRaises(OSError):
                os.fstat(descriptor)
        unlink.assert_called_once()
        temporary = self.database.parent / unlink.call_args.args[0]
        self.assertTrue(temporary.name.startswith(".user.tmp-"))
        self.assertEqual(temporary.read_bytes(), plan.new_database)
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual((self.database.parent / plan.backup_name).read_bytes(), original)

    def test_write_cleanup_preserves_primary_error_when_close_or_unlink_fails(self):
        directory = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, directory)
        for fail_close, fail_unlink in ((True, False), (False, True), (True, True)):
            name = f"write-failure-{fail_close}-{fail_unlink}"
            primary = OSError("injected write failure")
            opened = []

            def open_file(*args, **kwargs):
                descriptor = os.open(*args, **kwargs)
                opened.append(descriptor)
                return descriptor

            def close_file(descriptor):
                os.close(descriptor)
                if fail_close:
                    raise OSError("injected close failure")

            def unlink_file(*args, **kwargs):
                if fail_unlink:
                    raise OSError("injected unlink failure")
                return os.unlink(*args, **kwargs)

            with self.subTest(close=fail_close, unlink=fail_unlink), \
                    mock.patch.object(self.settings.os, "open", side_effect=open_file), \
                    mock.patch.object(self.settings.os, "write", side_effect=primary), \
                    mock.patch.object(self.settings.os, "close", side_effect=close_file), \
                    mock.patch.object(self.settings.os, "unlink", side_effect=unlink_file) as unlink:
                with self.assertRaises(OSError) as failure:
                    self.settings._write_new_at(directory, name, b"unwritten", (1200, 1300), 0o600)
            self.assertIs(failure.exception, primary)
            self.assertEqual(len(opened), 1)
            with self.assertRaises(OSError):
                os.fstat(opened[0])
            unlink.assert_called_once_with(name, dir_fd=directory)
            notes = "\n".join(failure.exception.__notes__)
            if fail_close:
                self.assertIn("injected close failure", notes)
            if fail_unlink:
                self.assertIn("injected unlink failure", notes)
            self.assertEqual((self.home / name).exists(), fail_unlink)

    def test_runtime_dconf_sources_are_rejected_before_database_creation(self):
        for relative in ("run/dconf/user/1200", "run/user/1200/dconf/profile",
                         "run/user/1200/dconf/user"):
            with self.subTest(path=relative):
                marker = self.root / relative
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_bytes(b"runtime state")
                try:
                    with self.assertRaisesRegex(ValueError, "runtime dconf"):
                        self.preflight()
                    self.assertFalse(self.database.parent.exists())
                finally:
                    marker.unlink()

    def test_unsupported_homes_are_rejected_by_preflight_and_apply(self):
        for home in ("/srv/tablet", "/home/tablet/nested", "/home/../tablet", "/home/Tablet"):
            with self.subTest(home=home):
                account = dict(self.account, home=home)
                with self.assertRaisesRegex(ValueError, "/home/<user>"):
                    self.preflight(account)
                plan = self.settings.Plan(home, 1200, 1300, None, None, b"unwritten", None)
                with self.assertRaisesRegex(ValueError, "/home/<user>"):
                    self.settings.apply(self.root, plan)
                self.assertFalse(self.database.parent.exists())


@unittest.skipUnless(shutil.which("glib-compile-schemas") and shutil.which("gsettings"),
                     "host glib-compile-schemas and gsettings are required")
class UbuntuGnomeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="psyche-ubuntu-gnome-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.root.chmod(0o755)
        self.tree = OwnedRoot(self.root)
        self.addCleanup(self.tree.owners.close)
        for name in ("chown", "lchown"):
            patcher = mock.patch.object(desktop.os, name, side_effect=self.tree.chown)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(desktop.gnome_user_settings, "os", self.tree.settings_os())
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(desktop, "RootTree", return_value=self.tree)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.populate()

    def node(self, path):
        self.assertTrue(path.startswith("/"))
        self.assertNotIn("..", Path(path).parts)
        file = self.root / path.lstrip("/")
        self.assertTrue(file.is_relative_to(self.root))
        return file

    def put(self, path, data, mode=0o644):
        file = self.node(path)
        # Every newly introduced directory is traversable by the sensor account.
        parents = [parent for parent in file.parents if not parent.exists()]
        file.parent.mkdir(parents=True, exist_ok=True)
        for parent in parents:
            parent.chmod(0o755)
        file.write_bytes(data.encode() if isinstance(data, str) else data)
        file.chmod(mode)

    def link(self, path, target):
        file = self.node(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        self.assertFalse(file.exists() or file.is_symlink())
        file.symlink_to(target)

    def remove(self, path):
        file = self.node(path)
        self.assertTrue(file.parent.resolve().is_relative_to(self.root))
        file.unlink()

    def populate(self):
        self.put("/usr/lib/os-release", 'ID=ubuntu\nVERSION_ID="26.10"\nVERSION_CODENAME=stonking\n')
        self.put("/var/lib/dpkg/status", "\n".join(
            f"Package: {name}\nStatus: install ok installed\nArchitecture: arm64\nVersion: 1\n"
            for name in desktop_profile.packages("gnome", "debian", "ubuntu")))
        self.put("/etc/passwd", "root:x:0:0:root:/root:/bin/sh\n"
                 "gdm:x:147:153:Gnome Display Manager:/var/lib/gdm3:/bin/false\n"
                 "fastrpc:x:257:267:FastRPC:/nonexistent:/usr/sbin/nologin\n")
        self.put("/etc/group", "root:x:0:\ngdm:x:153:\nvideo:x:44:\nrender:x:107:\n"
                 "input:x:108:\naudio:x:29:\nshadow:x:42:\nfastrpc:x:267:\n")
        self.put("/etc/shadow", "root:!:20000:0:99999:7:::\ngdm:!:20000:0:99999:7:::\n"
                 "fastrpc:!:20000:0:99999:7:::\n", 0o640)
        self.put("/etc/gshadow", "root:!::\ngdm:!::\nvideo:!::\nrender:!::\n"
                 "input:!::\naudio:!::\nshadow:!::\nfastrpc:!::\n", 0o640)
        for name in ("shadow", "gshadow"):
            self.tree.owners[self.node("/etc/" + name)] = (0, 42)
        self.put("/usr/share/wayland-sessions/ubuntu.desktop", "[Desktop Entry]\nName=Ubuntu\n"
                 "Exec=/usr/bin/gnome-session --session=ubuntu\nTryExec=/usr/bin/gnome-session\n"
                 "Type=Application\nDesktopNames=ubuntu;GNOME\nX-GDM-SessionRegisters=true\n")
        self.put("/usr/share/gnome-session/sessions/ubuntu.session", "[GNOME Session]\nName=Ubuntu\n")
        self.put("/usr/lib/systemd/user/org.gnome.Shell@.service", "[Unit]\n"
                 "AssertEnvironment=XDG_SESSION_TYPE=wayland\n[Service]\n"
                 "ExecStart=/usr/bin/gnome-shell --mode=%i\n")
        self.put("/usr/lib/systemd/user/gnome-session@ubuntu.target.d/ubuntu.session.conf",
                 "[Unit]\nRequires=gnome-session-services.target org.gnome.Shell@ubuntu.service\n")
        self.put("/usr/lib/systemd/system/gdm.service", "[Service]\n"
                 "ExecStartPre=/usr/share/gdm/generate-config\nExecStart=/usr/sbin/gdm3\n"
                 "[Install]\nAlias=display-manager.service\n")
        self.put("/etc/pam.d/common-session", "# Packaged common-session\n"
                 "session required pam_unix.so\nsession optional pam_systemd.so\n")
        for name in ("gdm-password", "gdm-autologin"):
            self.put("/etc/pam.d/" + name, "# Keep the distro PAM policy intact\n"
                     "auth requisite pam_nologin.so\n@include common-account\n"
                     "session required pam_loginuid.so\n@include common-session\n")
        for path in ("/usr/lib/aarch64-linux-gnu/security/pam_systemd.so",
                     "/usr/lib/aarch64-linux-gnu/libEGL_mesa.so.0",
                     "/usr/lib/aarch64-linux-gnu/libgbm.so.1",
                     "/usr/lib/aarch64-linux-gnu/libinput.so.10"):
            self.put(path, arm64_elf(("libc.so.6",)))
        for path in ("/usr/lib/systemd/system/systemd-logind.service",
                     "/usr/lib/systemd/system/graphical.target",
                     "/usr/lib/systemd/system/user@.service",
                     "/usr/lib/systemd/system/user-runtime-dir@.service",
                     "/usr/lib/systemd/system/systemd-user-sessions.service",
                     "/usr/lib/systemd/user/dbus.socket",
                     "/usr/lib/systemd/user/pipewire.service",
                     "/usr/lib/systemd/user/pipewire-pulse.service",
                     "/usr/lib/systemd/user/wireplumber.service"):
            self.put(path, "[Unit]\nDescription=Synthetic runtime fixture\n")
        for path in (*GNOME_PROGRAMS, *KEY_PROGRAMS, "/usr/bin/dash"):
            runpath = ":".join(GNOME_SHELL_RUNPATH_DIRS) if path == "/usr/bin/gnome-shell" else None
            self.put(path, arm64_elf(("libc.so.6",), INTERPRETER, runpath=runpath), 0o755)
        self.put(SCHEMA_FILE, SCHEMA_XML)
        self.link("/bin", "usr/bin")
        self.link("/lib", "usr/lib")
        self.link("/usr/bin/sh", "dash")
        self.link("/etc/os-release", "/usr/lib/os-release")
        self.populate_sensors()

    def populate_sensors(self):
        libraries = {
            "/usr/lib/aarch64-linux-gnu/libc.so.6": (),
            "/usr/lib/aarch64-linux-gnu/libglib-2.0.so.0": ("libc.so.6",),
            "/usr/lib/libhexagonrpc.so.0.5": ("libc.so.6",),
            "/usr/lib/libssc.so.2": ("libhexagonrpc.so.0", "libglib-2.0.so.0"),
        }
        for path, needed in libraries.items():
            self.put(path, arm64_elf(needed))
        self.link("/usr/lib/libhexagonrpc.so", "libhexagonrpc.so.0.5")
        self.link("/usr/lib/libhexagonrpc.so.0", "libhexagonrpc.so.0.5")
        self.link("/usr/lib/libssc.so", "libssc.so.2")
        self.put("/usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1", arm64_elf(), 0o755)
        self.link("/usr/lib/ld-linux-aarch64.so.1", "aarch64-linux-gnu/ld-linux-aarch64.so.1")
        for path in ("/usr/bin/python3.14", "/usr/bin/systemctl", "/usr/bin/gdbus",
                     "/usr/bin/qrtr-lookup", "/usr/bin/hexagonrpcd", "/usr/bin/qrtr-ns",
                     "/usr/libexec/iio-sensor-proxy", "/usr/lib/polkit-1/polkitd",
                     "/usr/bin/dbus-daemon"):
            needed = ("libssc.so.2",) if path.endswith("iio-sensor-proxy") else ("libc.so.6",)
            self.put(path, arm64_elf(needed, INTERPRETER), 0o755)
        self.link("/usr/bin/python3", "python3.14")
        modules = ("os.py stat.py posixpath.py genericpath.py abc.py io.py _collections_abc.py "
                   "_weakrefset.py _sitebuiltins.py site.py subprocess.py selectors.py signal.py "
                   "threading.py locale.py contextlib.py types.py warnings.py functools.py operator.py "
                   "reprlib.py enum.py copyreg.py weakref.py keyword.py codecs.py "
                   "encodings/__init__.py encodings/aliases.py encodings/utf_8.py "
                   "collections/__init__.py re/__init__.py re/_compiler.py "
                   "re/_parser.py re/_constants.py re/_casefix.py").split()
        for name in modules:
            self.put("/usr/lib/python3.14/" + name, "# Synthetic standard library source.\n")
        self.put("/usr/lib/python3.14/collections/__init__.py", COLLECTIONS_ALIAS)
        for name in ("_posixsubprocess", "fcntl", "select", "math"):
            self.put("/usr/lib/python3.14/lib-dynload/" + name + ".cpython-314-aarch64-linux-gnu.so",
                     arm64_elf(("libc.so.6",)))
        for unit, program in (("iio-sensor-proxy", "/usr/libexec/iio-sensor-proxy"),
                              ("polkit", "/usr/lib/polkit-1/polkitd"),
                              ("qrtr-ns", "/usr/bin/qrtr-ns"), ("dbus", "/usr/bin/dbus-daemon")):
            self.put("/usr/lib/systemd/system/" + unit + ".service",
                     f"[Unit]\nDescription=Synthetic prerequisite\n[Service]\nExecStart={program}\n")
        for path in ("persist/registry/registry/example.json", "registry/example.json"):
            self.put(SENSOR_ROOT + "/" + path, '{"synthetic": true}\n')
        self.put(SENSOR_ROOT + "/persist/registry/sns_reg_version", "1\n")

    def test_python_collections_abc_supports_physical_file_and_native_alias(self):
        initializer = "/usr/lib/python3.14/collections/__init__.py"
        module = "/usr/lib/python3.14/collections/abc.py"
        self.put(initializer, "# Synthetic legacy collections package.\n")
        self.put(module, "from _collections_abc import *\n")
        self.install()
        self.audit()
        self.remove(module)
        self.put(initializer, COLLECTIONS_ALIAS)
        self.install()
        self.audit()
        self.assertFalse(self.node(module).exists())

    def test_missing_python_collections_abc_fails_before_account_or_schema_writes(self):
        before = {path: self.tree.read(path)
                  for path in ("/etc/passwd", "/etc/group", "/etc/shadow", "/etc/gshadow")}
        self.put("/usr/lib/python3.14/collections/__init__.py", "# No native alias.\n")
        with self.assertRaisesRegex(ValueError, "collections.abc alias"):
            self.install()
        for path, expected in before.items():
            self.assertEqual(self.tree.read(path), expected, path)
        self.assertIsNone(self.tree.stat("/home/psyche"))
        self.assertIsNone(self.tree.stat(SCHEMAS + "/gschemas.compiled"))

    def test_python_collections_alias_still_requires_readable_sources_and_parents(self):
        self.install()
        for path in ("/usr/lib/python3.14/collections/__init__.py",
                     "/usr/lib/python3.14/_collections_abc.py"):
            original = self.tree.read(path)
            for fault in ("missing", "unreadable"):
                with self.subTest(path=path, fault=fault):
                    if fault == "missing":
                        self.remove(path)
                    else:
                        self.put(path, original, 0o640)
                    for check in (self.install, self.audit):
                        with self.assertRaisesRegex(ValueError, "Missing/unreadable Python sensor module"):
                            check()
                    self.put(path, original)
        parent = self.node("/usr/lib/python3.14/collections")
        parent.chmod(0o700)
        for check in (self.install, self.audit):
            with self.assertRaisesRegex(ValueError, "runtime directory is not traversable"):
                check()

    def test_python_collections_alias_does_not_hide_an_existing_unusable_file(self):
        self.install()
        path = "/usr/lib/python3.14/collections/abc.py"
        self.put(path, "from _collections_abc import *\n", 0o640)
        for check in (self.install, self.audit):
            with self.assertRaisesRegex(ValueError, "Missing/unreadable Python sensor module"):
                check()
        self.remove(path)
        self.link(path, "missing.py")
        for check in (self.install, self.audit):
            with self.assertRaisesRegex(ValueError, "Missing/unreadable Python sensor module"):
                check()

    def test_python_collections_alias_is_checked_again_during_readback(self):
        self.install()
        self.put("/usr/lib/python3.14/collections/__init__.py", COLLECTIONS_ALIAS + "abc = None\n")
        with self.assertRaisesRegex(ValueError, "collections.abc alias"):
            self.audit()

    def test_sensor_modules_support_shared_builtin_and_mixed_layouts(self):
        modules = ("_posixsubprocess", "fcntl", "select", "math")
        for builtins in ((), modules, ("fcntl", "math")):
            with self.subTest(builtins=builtins):
                self.put("/usr/bin/python3.14", python_builtin_elf(builtins) if builtins else
                         arm64_elf(("libc.so.6",), INTERPRETER), 0o755)
                for module in modules:
                    path = "/usr/lib/python3.14/lib-dynload/" + module + ".cpython-314-aarch64-linux-gnu.so"
                    self.put(path, arm64_elf(("libc.so.6",)))
                    if module in builtins:
                        self.remove(path)
                self.install()
                self.audit()

    def test_missing_sensor_extension_without_builtin_fails_before_writes(self):
        before = {path: self.tree.read(path)
                  for path in ("/etc/passwd", "/etc/group", "/etc/shadow", "/etc/gshadow")}
        self.remove("/usr/lib/python3.14/lib-dynload/select.cpython-314-aarch64-linux-gnu.so")
        self.put("/usr/bin/python3.14", arm64_elf(("libc.so.6",), INTERPRETER) + b"PyInit_select\0", 0o755)
        with self.assertRaisesRegex(ValueError, "Missing Python native sensor module or verified builtin"):
            self.install()
        for path, expected in before.items():
            self.assertEqual(self.tree.read(path), expected, path)
        self.assertIsNone(self.tree.stat("/home/psyche"))
        self.assertIsNone(self.tree.stat(SCHEMAS + "/gschemas.compiled"))

    def test_builtin_python_still_requires_its_native_dependency_closure(self):
        data = python_builtin_elf()
        self.put("/usr/bin/python3.14", data, 0o755)
        for module in ("_posixsubprocess", "fcntl", "select", "math"):
            self.remove("/usr/lib/python3.14/lib-dynload/" + module + ".cpython-314-aarch64-linux-gnu.so")
        self.install()
        self.put("/usr/bin/python3.14", data.replace(b"libc.so.6\0", b"lost.so.6\0"), 0o755)
        with self.assertRaisesRegex(ValueError, "Unresolved native sensor dependency"):
            self.install()
        with self.assertRaisesRegex(ValueError, "Unresolved native sensor dependency"):
            self.audit()

    def test_existing_shared_module_is_checked_even_if_also_builtin(self):
        self.put("/usr/bin/python3.14", python_builtin_elf(), 0o755)
        self.remove("/usr/lib/python3.14/lib-dynload/fcntl.cpython-314-aarch64-linux-gnu.so")
        self.install()
        self.put("/usr/lib/python3.14/lib-dynload/select.cpython-314-aarch64-linux-gnu.so",
                 arm64_elf(("libc.so.6",), machine=62))
        with self.assertRaisesRegex(ValueError, "native ELF64 little-endian AArch64"):
            self.install()
        with self.assertRaisesRegex(ValueError, "native ELF64 little-endian AArch64"):
            self.audit()

    def install(self, environment=None, desktop_name="gnome", distro="ubuntu"):
        desktop.install(self.root, desktop_name, environ=environment or {}, distro=distro)

    def audit(self, environment=None, desktop_name="gnome", distro="ubuntu"):
        environment = environment or {}
        desktop.audit_desktop(self.tree.read, self.tree.stat, self.tree.link,
                              desktop.desktop_account(environment),
                              environment.get("PSYCHE_ROOT_PASSWORD_HASH", ""), self.tree.children,
                              desktop=desktop_name, distro=distro)

    def schema_value(self, schema, key, desktop_name="ubuntu:GNOME"):
        command = shutil.which("gsettings")
        if command is None:
            self.skipTest("host gsettings is required to read compiled defaults")
        result = subprocess.run([command, "--schemadir", str(self.node(SCHEMAS)), "get", schema, key],
                                env={**os.environ, "GSETTINGS_BACKEND": "memory",
                                     "XDG_CURRENT_DESKTOP": desktop_name},
                                capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def test_install_audit_dynamic_gdm_ids_and_packaged_pam_preserved(self):
        pam_paths = ("/etc/pam.d/common-session", "/etc/pam.d/gdm-password", "/etc/pam.d/gdm-autologin")
        original = {path: self.tree.read(path) for path in pam_paths}
        self.install()
        self.audit()
        self.assertEqual(self.tree.stat("/var/lib/gdm3"), (0o750, 147, 153))
        self.assertEqual(self.tree.stat("/home/psyche/MTP"), (0o755, 1000, 1000))
        self.assertEqual(self.tree.stat("/etc/shadow"), (0o640, 0, 42))
        for path, expected in original.items():
            self.assertEqual(self.tree.read(path), expected, path)
        self.assertIn(b"root:!:", self.tree.read("/etc/shadow"))
        self.assertIn(b"psyche:!:", self.tree.read("/etc/shadow"))
        self.assertIn(b"AutomaticLogin=psyche\n", self.tree.read("/etc/gdm3/custom.conf"))
        self.assertIn(b"FallbackSession=ubuntu\nXorgEnable=false\n", self.tree.read("/etc/gdm3/custom.conf"))
        self.assertEqual(self.tree.link("/etc/systemd/system/display-manager.service"),
                         "/usr/lib/systemd/system/gdm.service")
        self.assertEqual(self.tree.read("/etc/X11/default-display-manager"), b"/usr/sbin/gdm3\n")
        self.assertIsNone(self.tree.stat("/etc/sddm.conf"))

    def test_different_package_assigned_gdm_ids_are_used(self):
        self.put("/etc/passwd", self.tree.read("/etc/passwd").replace(b"gdm:x:147:153:", b"gdm:x:351:359:"))
        self.put("/etc/group", self.tree.read("/etc/group").replace(b"gdm:x:153:", b"gdm:x:359:"))
        self.install()
        self.audit()
        self.assertEqual(self.tree.stat("/var/lib/gdm3"), (0o750, 351, 359))

    def test_custom_account_and_mtp_use_requested_identity(self):
        # Recognizable password-field sentinels, never real crypt digests.
        password_marker = "$synthetic_fixture"
        environment = {"PSYCHE_DESKTOP_USER": "tablet", "PSYCHE_DESKTOP_UID": "1200",
                       "PSYCHE_DESKTOP_GID": "1300",
                       "PSYCHE_DESKTOP_PASSWORD_HASH": password_marker + "_desktop",
                       "PSYCHE_ROOT_PASSWORD_HASH": password_marker + "_root"}
        home = desktop.desktop_account(environment)["home"]
        default_home = desktop.desktop_account({})["home"]
        self.install(environment)
        self.audit(environment)
        self.assertEqual(self.tree.stat(home + "/MTP"), (0o755, 1200, 1300))
        self.assertEqual(self.tree.stat(home + "/Pictures"), (0o755, 1200, 1300))
        self.assertIn(b"AutomaticLogin=tablet\n", self.tree.read("/etc/gdm3/custom.conf"))
        mtp = self.tree.read("/etc/umtprd/umtprd.conf")
        self.assertIn(b"default_uid 1200\n", mtp)
        self.assertIn(b"default_gid 1300\n", mtp)
        self.assertIn(f'storage "{home}/MTP"'.encode(), mtp)
        self.assertNotIn((default_home + "/").encode(), mtp)
        self.assertIsNone(self.tree.stat(default_home))
        for variable in ("PSYCHE_DESKTOP_PASSWORD_HASH", "PSYCHE_ROOT_PASSWORD_HASH"):
            with self.subTest(variable=variable), self.assertRaisesRegex(ValueError, "shadow password"):
                self.audit(dict(environment, **{variable: password_marker + "_other"}))

    def test_install_migrates_existing_user_database_and_reinstall_preserves_it(self):
        environment = {"PSYCHE_DESKTOP_USER": "tablet", "PSYCHE_DESKTOP_UID": "1200",
                       "PSYCHE_DESKTOP_GID": "1300"}
        account = desktop.desktop_account(environment)
        home = account["home"]
        settings = desktop.gnome_user_settings
        database_path = home + "/.config/dconf/user"
        original = dconf_database()
        self.put(database_path, original, 0o600)
        self.node(home + "/.config/dconf").chmod(0o700)
        layout = b'<monitors version="2"><configuration/></monitors>\n'
        layout_path = home + "/.config/monitors.xml"
        self.put(layout_path, layout, 0o600)
        for path in (home, home + "/.config", home + "/.config/dconf", database_path,
                     layout_path):
            self.tree.owners[self.node(path)] = (1200, 1300)
        raw_before = settings.gnome_dconf.raw_values(original)
        inode_before = self.node(database_path).stat().st_ino
        self.install(environment)
        self.audit(environment)
        updated = self.tree.read(database_path)
        self.assertEqual(settings.gnome_dconf.read_database(updated)[settings.SCALING_KEY],
                         "uint32 2")
        raw_after = settings.gnome_dconf.raw_values(updated)
        self.assertEqual({key: value for key, value in raw_after.items()
                          if key != settings.SCALING_KEY},
                         {key: value for key, value in raw_before.items()
                          if key != settings.SCALING_KEY})
        self.assertNotEqual(self.node(database_path).stat().st_ino, inode_before)
        backup_path = home + "/.config/dconf/user.backup-" + hashlib.sha256(original).hexdigest()
        self.assertEqual(self.tree.read(backup_path), original)
        self.assertEqual(self.tree.stat(database_path), (0o600, 1200, 1300))
        self.assertEqual(self.tree.stat(backup_path), (0o600, 1200, 1300))
        before = {path.name: (path.stat(), path.read_bytes())
                  for path in self.node(home + "/.config/dconf").iterdir()}
        self.install(environment)
        self.audit(environment)
        self.assertEqual({path.name: (path.stat(), path.read_bytes())
                          for path in self.node(home + "/.config/dconf").iterdir()}, before)
        self.assertEqual(self.tree.read(layout_path), layout)

    def test_all_sleep_paths_are_masked_and_audit_rejects_each_missing_mask(self):
        self.install()
        self.audit()
        for name in SLEEP_TARGETS:
            path = f"/etc/systemd/system/{name}.target"
            with self.subTest(target=name):
                self.assertEqual(self.tree.link(path), "/dev/null")
                self.remove(path)
                try:
                    with self.assertRaisesRegex(ValueError, "unit is not enabled"):
                        self.audit()
                finally:
                    self.link(path, "/dev/null")

    def test_manifest_keeps_ubuntu_identity_and_session(self):
        self.install()
        manifest = json.loads(self.tree.read("/etc/psyche-desktop-profile.json"))
        self.assertEqual({key: manifest[key] for key in ("schema", "family", "distro", "desktop", "session",
                                                       "display_manager", "service")},
                         {"schema": 1, "family": "debian", "distro": "ubuntu", "desktop": "gnome",
                          "session": "ubuntu.desktop", "display_manager": "gdm3", "service": "gdm"})
        self.assertEqual(manifest["daemon_account"]["home"], "/var/lib/gdm3")
        self.assertIn("ubuntu-session", manifest["packages"])
        self.assertNotIn("sddm", manifest["packages"])
        manifest["distro"] = "debian"
        self.put("/etc/psyche-desktop-profile.json", json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "Desktop settings differ"):
            self.audit()

    def test_unsupported_distro_desktop_combinations_fail_without_writes(self):
        before = self.tree.read("/etc/passwd"), self.tree.read("/etc/shadow")
        for distro, name in (("debian", "gnome"), ("ubuntu", "kde")):
            with self.subTest(distro=distro, desktop=name), self.assertRaises(ValueError):
                self.install(desktop_name=name, distro=distro)
            self.assertEqual((self.tree.read("/etc/passwd"), self.tree.read("/etc/shadow")), before)

    def test_wrong_base_release_or_unconfigured_packages_fail_before_account_changes(self):
        original_release = self.tree.read("/usr/lib/os-release")
        original_status = self.tree.read("/var/lib/dpkg/status")
        cases = (("/usr/lib/os-release", b"ID=debian\nVERSION_CODENAME=stonking\n"),
                 ("/usr/lib/os-release", b"ID=ubuntu\nVERSION_CODENAME=tenacious\n"),
                 ("/var/lib/dpkg/status", original_status.replace(b"install ok installed", b"install ok unpacked", 1)),
                 ("/var/lib/dpkg/status", original_status.replace(b"Architecture: arm64", b"Architecture: amd64", 1)),
                 ("/var/lib/dpkg/status", original_status.replace(b"Version: 1", b"Version: 1\nTriggers-Pending: update", 1)))
        before = self.tree.read("/etc/passwd"), self.tree.read("/etc/shadow")
        for path, value in cases:
            with self.subTest(path=path, value=value[:60]):
                self.put(path, value)
                try:
                    with self.assertRaises(ValueError):
                        self.install()
                    self.assertEqual((self.tree.read("/etc/passwd"), self.tree.read("/etc/shadow")), before)
                finally:
                    self.put("/usr/lib/os-release", original_release)
                    self.put("/var/lib/dpkg/status", original_status)

    def test_missing_wrong_arch_or_nonexecutable_session_and_key_programs_are_rejected(self):
        self.install()
        for path in (*GNOME_PROGRAMS, *KEY_PROGRAMS):
            original = self.tree.read(path)
            for fault in ("missing", "amd64", "nonexecutable", "wrong-interpreter"):
                with self.subTest(path=path, fault=fault):
                    if fault == "missing":
                        self.remove(path)
                    elif fault == "amd64":
                        self.put(path, arm64_elf(("libc.so.6",), INTERPRETER, machine=62), 0o755)
                    elif fault == "nonexecutable":
                        self.put(path, original, 0o644)
                    else:
                        self.put(path, arm64_elf(("libc.so.6",), "/lib/ld-musl-aarch64.so.1"), 0o755)
                    try:
                        with self.assertRaises(ValueError):
                            self.install()
                        with self.assertRaises(ValueError):
                            self.audit()
                    finally:
                        self.put(path, original, 0o755)

    def test_official_gnome_shell_runpaths_are_accepted_by_install_and_audit(self):
        path = "/usr/bin/gnome-shell"
        for runpath in (*GNOME_SHELL_RUNPATH_DIRS, ":".join(GNOME_SHELL_RUNPATH_DIRS)):
            with self.subTest(runpath=runpath):
                self.put(path, arm64_elf(("libc.so.6",), INTERPRETER, runpath=runpath), 0o755)
                self.install()
                self.audit()

    def test_unknown_or_dynamic_gnome_shell_runpaths_are_rejected_by_install_and_audit(self):
        self.install()
        path = "/usr/bin/gnome-shell"
        original = self.tree.read(path)
        official = ":".join(GNOME_SHELL_RUNPATH_DIRS)
        rejected = ("/opt/synthetic-gnome", "/usr/lib/aarch64-linux-gnu/mutter-52",
                    "$ORIGIN", "$ORIGIN/../lib", "usr/lib/gnome-shell", "../gnome-shell",
                    official + ":/opt/synthetic-gnome", official + ":", ":" + official,
                    "/usr/lib/gnome-shell/../synthetic-gnome")
        for runpath in rejected:
            with self.subTest(runpath=runpath):
                self.put(path, arm64_elf(("libc.so.6",), INTERPRETER, runpath=runpath), 0o755)
                try:
                    with self.assertRaisesRegex(ValueError, "RUNPATH"):
                        self.install()
                    with self.assertRaisesRegex(ValueError, "RUNPATH"):
                        self.audit()
                finally:
                    self.put(path, original, 0o755)
        self.audit()

    def test_gnome_private_runpaths_remain_rejected_for_other_desktop_programs(self):
        self.install()
        for path in (*GNOME_PROGRAMS, *KEY_PROGRAMS):
            if path == "/usr/bin/gnome-shell":
                continue
            original = self.tree.read(path)
            for runpath in (*GNOME_SHELL_RUNPATH_DIRS, ":".join(GNOME_SHELL_RUNPATH_DIRS)):
                with self.subTest(path=path, runpath=runpath):
                    self.put(path, arm64_elf(("libc.so.6",), INTERPRETER, runpath=runpath), 0o755)
                    try:
                        with self.assertRaisesRegex(ValueError, "RUNPATH"):
                            self.install()
                        with self.assertRaisesRegex(ValueError, "RUNPATH"):
                            self.audit()
                    finally:
                        self.put(path, original, 0o755)
        self.audit()

    def test_gnome_private_runpaths_remain_rejected_for_sensor_programs(self):
        self.install()
        path = "/usr/libexec/iio-sensor-proxy"
        original = self.tree.read(path)
        for runpath in (*GNOME_SHELL_RUNPATH_DIRS, ":".join(GNOME_SHELL_RUNPATH_DIRS)):
            with self.subTest(runpath=runpath):
                self.put(path, arm64_elf(("libssc.so.2",), INTERPRETER, runpath=runpath), 0o755)
                try:
                    with self.assertRaisesRegex(ValueError, "RUNPATH"):
                        self.install()
                    with self.assertRaisesRegex(ValueError, "RUNPATH"):
                        self.audit()
                finally:
                    self.put(path, original, 0o755)
        self.audit()

    def test_wayland_session_and_pam_must_keep_ubuntu_logind_contract(self):
        self.install()
        changes = {
            "/usr/share/wayland-sessions/ubuntu.desktop": "[Desktop Entry]\nExec=/usr/bin/gnome-session --session=gnome\n",
            "/etc/pam.d/common-session": "# session optional pam_systemd.so\n",
            "/etc/pam.d/gdm-autologin": "# @include common-session\n",
            "/etc/pam.d/gdm-password": "# @include common-session\n",
            "/usr/lib/systemd/system/gdm.service": "[Service]\nExecStart=/usr/sbin/not-gdm3\n",
        }
        for path, replacement in changes.items():
            original = self.tree.read(path)
            with self.subTest(path=path):
                self.put(path, replacement)
                try:
                    with self.assertRaises(ValueError):
                        self.audit()
                finally:
                    self.put(path, original)

    def test_compiled_cache_exposes_phone_defaults_with_host_gsettings(self):
        self.install()
        expected = (("org.gnome.desktop.a11y.applications", "screen-keyboard-enabled", "true"),
                    ("org.gnome.desktop.interface", "scaling-factor", "uint32 2"),
                    ("org.gnome.desktop.session", "idle-delay", "uint32 300"),
                    ("org.gnome.desktop.screensaver", "lock-enabled", "false"),
                    ("org.gnome.desktop.screensaver", "ubuntu-lock-on-suspend", "false"),
                    ("org.gnome.settings-daemon.plugins.power", "sleep-inactive-battery-type", "'nothing'"),
                    ("org.gnome.settings-daemon.peripherals.touchscreen", "orientation-lock", "false"),
                    ("org.gnome.settings-daemon.plugins.media-keys", "volume-up-static", "@as []"))
        for context in ("ubuntu:GNOME", "GNOME-Greeter:GNOME"):
            for schema, key, value in expected:
                with self.subTest(context=context, schema=schema, key=key):
                    self.assertEqual(self.schema_value(schema, key, context), value)

    def test_desktop_specific_vendor_conflict_is_rejected_before_writes(self):
        before = {path: self.tree.read(path)
                  for path in ("/etc/passwd", "/etc/group", "/etc/shadow", "/etc/gshadow")}
        path = SCHEMAS + "/10_synthetic_vendor.gschema.override"
        # GLib's :desktop defaults take precedence over later generic overrides.
        for context in ("ubuntu", "GNOME-Greeter"):
            with self.subTest(context=context):
                self.put(path, f"[org.gnome.desktop.a11y.applications:{context}]\n"
                         "screen-keyboard-enabled=false\n")
                with self.assertRaisesRegex(ValueError, "GNOME default is overridden"):
                    self.install()
                for account_path, expected in before.items():
                    self.assertEqual(self.tree.read(account_path), expected, account_path)
                self.assertIsNone(self.tree.stat("/home/psyche"))
                self.assertIsNone(self.tree.stat(SCHEMAS + "/gschemas.compiled"))

    def assert_unknown_override_target_rejected(self, name):
        before = {path: self.tree.read(path)
                  for path in ("/etc/passwd", "/etc/group", "/etc/shadow", "/etc/gshadow")}
        self.put(SCHEMA_FILE, SCHEMA_XML.replace(name, name + "-missing", 1))
        with self.assertRaises(ValueError):
            self.install()
        for path, expected in before.items():
            self.assertEqual(self.tree.read(path), expected, path)
        self.assertIsNone(self.tree.stat("/home/psyche"))
        self.assertIsNone(self.tree.stat(SCHEMAS + "/gschemas.compiled"))

    def test_unknown_schema_in_phone_override_is_rejected_before_writes(self):
        self.assert_unknown_override_target_rejected("org.gnome.desktop.a11y.applications")

    def test_unknown_key_in_phone_override_is_rejected_before_writes(self):
        self.assert_unknown_override_target_rejected("screen-keyboard-enabled")

    def test_corrupted_compiled_cache_is_rejected_by_audit(self):
        self.install()
        path = SCHEMAS + "/gschemas.compiled"
        original = self.tree.read(path)
        self.assertTrue(original)
        for bad in (b"not a GLib schema cache\n", original[:-1]):
            with self.subTest(size=len(bad)):
                self.put(path, bad)
                with self.assertRaisesRegex(ValueError, "Desktop settings differ"):
                    self.audit()
        self.put(path, original)
        self.audit()

    def test_valid_but_incorrect_compiled_cache_is_rejected_by_audit(self):
        self.install()
        # This cache is valid GLib data but lacks the phone's default overrides.
        with tempfile.TemporaryDirectory(prefix="psyche-other-schema-cache-") as temporary:
            directory = Path(temporary)
            (directory / "org.example.synthetic.gschema.xml").write_text(SCHEMA_XML)
            subprocess.run([shutil.which("glib-compile-schemas"), "--strict", temporary],
                           capture_output=True, check=True)
            other_cache = (directory / "gschemas.compiled").read_bytes()
        path = SCHEMAS + "/gschemas.compiled"
        self.assertNotEqual(self.tree.read(path), other_cache)
        self.put(path, other_cache)
        self.assertEqual(self.schema_value("org.gnome.desktop.a11y.applications",
                                           "screen-keyboard-enabled"), "false")
        with self.assertRaisesRegex(ValueError, "Desktop settings differ"):
            self.audit()

    def test_changed_shipped_override_is_rejected_by_audit(self):
        self.install()
        path = SCHEMAS + "/zz_99_psyche.gschema.override"
        original = self.tree.read(path)
        self.put(path, original.replace(b"screen-keyboard-enabled=true", b"screen-keyboard-enabled=false"))
        with self.assertRaisesRegex(ValueError, "Desktop settings differ"):
            self.audit()


class SensorElfRunpathTests(unittest.TestCase):
    def test_default_sensor_parser_keeps_standard_runpath_support(self):
        data = arm64_elf(("libssc.so.2", "libc.so.6"), INTERPRETER,
                         runpath="/usr/lib/aarch64-linux-gnu:/usr/lib")
        self.assertEqual(desktop.elf_requirements(data, "/usr/libexec/iio-sensor-proxy"),
                         (INTERPRETER, ("libssc.so.2", "libc.so.6"),
                          ("/usr/lib/aarch64-linux-gnu", "/usr/lib")))

    def test_default_sensor_parser_rejects_gnome_private_runpaths(self):
        for runpath in (*GNOME_SHELL_RUNPATH_DIRS, ":".join(GNOME_SHELL_RUNPATH_DIRS)):
            for path in ("/usr/libexec/iio-sensor-proxy", "/usr/bin/gnome-shell"):
                with self.subTest(path=path, runpath=runpath):
                    data = arm64_elf(("libc.so.6",), INTERPRETER, runpath=runpath)
                    with self.assertRaisesRegex(ValueError, "RUNPATH"):
                        desktop.elf_requirements(data, path)


class ExplicitDistroProfileTests(unittest.TestCase):
    def test_explicit_distro_requires_its_registered_family(self):
        for distro, family, expected in (("debian", "alpine", "debian"),
                                         ("arch", "debian", "arch"),
                                         ("alpine", "debian", "alpine"),
                                         ("ubuntu", "alpine", "debian")):
            with self.subTest(distro=distro, family=family):
                with self.assertRaisesRegex(ValueError, f"{distro}: desktop family must be {expected}"):
                    desktop_profile.profile_data("console", family, distro)

    def test_unknown_explicit_distro_is_rejected(self):
        for function in (desktop_profile.profile_data, desktop_profile.manifest):
            with self.subTest(function=function.__name__):
                with self.assertRaisesRegex(ValueError, "unsupported desktop distribution 'synthetic-unknown'"):
                    function("console", "alpine", "synthetic-unknown")

    def test_valid_explicit_distro_family_pairs_remain_available(self):
        for distro, family in (("alpine", "alpine"), ("debian", "debian"),
                               ("arch", "arch"), ("ubuntu", "debian")):
            with self.subTest(distro=distro, family=family):
                profile = desktop_profile.profile_data("console", family, distro)
                self.assertEqual(profile["desktop"], "console")
                self.assertIsNone(profile["session"])

    def test_alpine_and_ubuntu_gnome_keep_distinct_profile_contracts(self):
        alpine = desktop_profile.manifest("gnome", "alpine", "alpine")
        ubuntu = desktop_profile.manifest("gnome", "debian", "ubuntu")
        self.assertEqual((alpine["session"], alpine["display_manager"], alpine["daemon_account"]["home"]),
                         ("gnome.desktop", "gdm", "/var/lib/gdm"))
        self.assertEqual((alpine["daemon_account"]["uid"], alpine["daemon_account"]["gid"]), (32, 32))
        self.assertEqual((ubuntu["distro"], ubuntu["family"], ubuntu["session"],
                          ubuntu["display_manager"], ubuntu["daemon_account"]["home"]),
                         ("ubuntu", "debian", "ubuntu.desktop", "gdm3", "/var/lib/gdm3"))
        self.assertNotIn("uid", ubuntu["daemon_account"])
        self.assertNotIn("gid", ubuntu["daemon_account"])
        self.assertNotEqual(alpine, ubuntu)


class UbuntuGnomeReleaseTests(unittest.TestCase):
    """Use real create/verify calls with independently checksummed inert files."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="psyche-ubuntu-release-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.bundle = self.base / "bundle"
        self.bundle.mkdir()
        self.release = "7.2.0-psyche"
        self.kernel_commit = "2" * 40
        self.userspace_commit = "3" * 40
        self.userspace_id = "synthetic-userspace-source"
        files = {
            ".config": b"# Synthetic kernel config\n",
            "Image": b"synthetic kernel image\n",
            "kernel.release": (self.release + "\n").encode(),
            "reboot-bootloader": b"synthetic rescue helper\n",
            "sm8250-xiaomi-psyche.dtb": b"synthetic device tree\n",
            "source.commit": (self.kernel_commit + "\n").encode(),
            f"modules/lib/modules/{self.release}/kernel/synthetic.ko": b"synthetic module\n",
        }
        for name, content in files.items():
            path = self.bundle / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        sums = "".join(f"{hashlib.sha256(files[name]).hexdigest()}  ./{name}\n" for name in sorted(files))
        (self.bundle / "SHA256SUMS").write_text(sums)
        self.bundle_id = hashlib.sha256(sums.encode()).hexdigest()
        self.boot = self.base / "boot.img"
        self.rootfs = self.base / "rootfs.img"
        self.profile = self.base / "desktop-profile.json"
        self.output = self.base / "compatibility.json"
        self.boot.write_bytes(b"synthetic Ubuntu boot image\n")
        self.rootfs.write_bytes(b"synthetic Ubuntu GNOME rootfs image\n")
        self.write_profile("ubuntu")

    def write_profile(self, distro):
        family = "debian" if distro == "ubuntu" else "alpine"
        self.profile.write_text(json.dumps(desktop_profile.manifest("gnome", family, distro)))

    def create(self, distro="ubuntu"):
        return release_manifest.create(self.bundle, self.boot, self.rootfs, self.profile,
                                       self.userspace_commit, self.userspace_id, self.output,
                                       distro=distro)

    def test_ubuntu_gnome_manifest_create_verify_roundtrip(self):
        created = self.create()
        self.assertEqual(json.loads(self.output.read_text()), created)
        self.assertEqual(release_manifest.verify(self.output), created)
        self.assertEqual(release_manifest.verify(self.output, self.bundle), created)
        self.assertEqual(created["kernel"]["bundle_id"], self.bundle_id)
        self.assertEqual(created["kernel"]["source_commit"], self.kernel_commit)
        self.assertEqual(created["kernel"]["module_abi"], self.release)
        self.assertEqual((created["rootfs"]["distro"], created["rootfs"]["desktop"],
                          created["rootfs"]["userspace_commit"], created["rootfs"]["userspace_source_id"]),
                         ("ubuntu", "gnome", self.userspace_commit, self.userspace_id))
        self.assertEqual(created["boot"]["sha256"], hashlib.sha256(self.boot.read_bytes()).hexdigest())
        self.assertEqual(created["rootfs"]["image_sha256"], hashlib.sha256(self.rootfs.read_bytes()).hexdigest())
        self.assertEqual(created["rootfs"]["desktop_profile_sha256"],
                         hashlib.sha256(self.profile.read_bytes()).hexdigest())

    def test_create_rejects_cross_distribution_gnome_profile(self):
        for profile_distro, release_distro in (("alpine", "ubuntu"), ("ubuntu", "alpine")):
            with self.subTest(profile=profile_distro, release=release_distro):
                self.write_profile(profile_distro)
                with self.assertRaisesRegex(ValueError, "Desktop profile does not match the registered profile"):
                    self.create(release_distro)
                self.assertFalse(self.output.exists())

    def test_verify_rejects_ubuntu_gnome_relabelled_as_alpine(self):
        manifest = self.create()
        # Both distros support GNOME; rejecting this needs the actual profile identity.
        manifest["rootfs"]["distro"] = "alpine-nura"
        self.output.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "Desktop profile does not match the registered profile"):
            release_manifest.verify(self.output, self.bundle)

    def test_verify_rejects_alpine_profile_even_with_updated_checksum(self):
        manifest = self.create()
        self.write_profile("alpine")
        manifest["rootfs"]["desktop_profile_sha256"] = hashlib.sha256(self.profile.read_bytes()).hexdigest()
        self.output.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "Desktop profile does not match the registered profile"):
            release_manifest.verify(self.output, self.bundle)

    def test_roundtrip_checks_the_actual_synthetic_bundle_checksum(self):
        self.create()
        (self.bundle / "Image").write_bytes(b"changed synthetic kernel image\n")
        with self.assertRaisesRegex(ValueError, "Checksum mismatch: Image"):
            release_manifest.verify(self.output, self.bundle)


if __name__ == "__main__":
    unittest.main()
