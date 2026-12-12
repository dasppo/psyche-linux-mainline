#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Validate and update an offline dconf user database using host tools only.

read_database(data) returns {absolute_key: annotated_GVariant_text}.
raw_values(data) returns {absolute_key: complete_serialized_outer_variant}.
scale_database(data_or_None) sets the interface scaling-factor to uint32 2.
All three interfaces raise ValueError when validation cannot be completed.

The accepted GVDB subset is deliberately narrow: little endian, version/options
zero, no bloom words, one ordinary dconf directory tree, and only L/v items.
Components use ASCII letters, digits, underscore, dot, colon, at, plus or minus.
Shared ranges, unused data, nested tables, locks and empty databases are refused.
Limits below are support boundaries, not general GVDB format restrictions.

Every original outer variant is checked in host libglib with trusted=FALSE and
is_normal_form before decoding it.  The dump must enumerate each raw value once
and agree with its annotated GLib representation.  Changing a database additionally
requires an unchanged-dump compile to preserve every value's serialized bytes;
the final compile must preserve all non-target values' serialized bytes.  This
checks host GLib's normal form, not GSettings schema validity or target versions.
No target binaries, writable dconf clients, session buses or services are used.

Format references (this module is an independent implementation):
https://gitlab.gnome.org/GNOME/gvdb/-/blob/4758f6fb7f889e074e13df3f914328f3eecb1fd3/gvdb/gvdb-format.h
https://gitlab.gnome.org/GNOME/dconf/-/blob/0.49.0/bin/dconf.c
https://docs.gtk.org/glib/method.Variant.is_normal_form.html
"""

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import re
import selectors
import stat
import struct
import subprocess
import sys
import sysconfig
import tempfile
import time


SCALING_KEY = "/org/gnome/desktop/interface/scaling-factor"
SCALING_VALUE = "uint32 2"
_SCALING_RAW = b"\x02\x00\x00\x00\x00u"
_OVERRIDE = b"[org/gnome/desktop/interface]\nscaling-factor=uint32 2\n"
_MAX_DATABASE = 8 * 1024 * 1024
_MAX_ITEMS = 65536
_MAX_NAME = 4096
_MAX_DEPTH = 128
_MAX_TEXT = 64 * 1024 * 1024
_COMMAND_TIMEOUT = 30
_COMPONENT = re.compile(r"[A-Za-z0-9_.:@+\-]+\Z", re.ASCII)
_NO_PARENT = 0xFFFFFFFF
_ITEM = struct.Struct("<IIIHBBII")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


@dataclass(frozen=True)
class _Item:
    hash_value: int
    parent: int
    fragment: str
    kind: int
    start: int
    end: int


@dataclass(frozen=True)
class _Database:
    typed: dict[str, str]
    raw: dict[str, bytes]


class _GLib:
    """Keep the original byte buffer alive through validation and final unref."""

    def __init__(self):
        _require(sys.byteorder == "little", "Only little-endian hosts are supported")
        multiarch = sysconfig.get_config_var("MULTIARCH") or ""
        directories = []
        if re.fullmatch(r"[A-Za-z0-9_\-]+", multiarch):
            directories.extend((Path("/usr/lib") / multiarch,
                                Path("/lib") / multiarch))
        directories.extend(map(Path, ("/usr/lib64", "/lib64", "/usr/lib", "/lib")))
        library = None
        for directory in directories:
            candidate = directory / "libglib-2.0.so.0"
            if candidate.is_file():
                library = candidate.resolve(strict=True)
                break
        _require(library is not None, "Host libglib-2.0 is required for payload validation")
        try:
            self.lib = ctypes.CDLL(str(library))
            pointer = ctypes.c_void_p
            self.new = self._bind("g_variant_new_from_data", pointer,
                                  ctypes.c_char_p, pointer, ctypes.c_size_t,
                                  ctypes.c_int, pointer, pointer)
            self.sink = self._bind("g_variant_ref_sink", pointer, pointer)
            self.normal = self._bind("g_variant_is_normal_form", ctypes.c_int, pointer)
            self.child = self._bind("g_variant_get_variant", pointer, pointer)
            self.size = self._bind("g_variant_get_size", ctypes.c_size_t, pointer)
            self.data = self._bind("g_variant_get_data", pointer, pointer)
            self.print = self._bind("g_variant_print", pointer, pointer, ctypes.c_int)
            self.unref = self._bind("g_variant_unref", None, pointer)
            self.free = self._bind("g_free", None, pointer)
        except (AttributeError, OSError):
            raise ValueError("Host GLib cannot provide mandatory payload validation") from None

    def _bind(self, name, result, *arguments):
        function = getattr(self.lib, name)
        function.restype = result
        function.argtypes = list(arguments)
        return function

    def validate(self, payload):
        # uint64 storage gives the outer variant its required 8-byte alignment.
        storage = (ctypes.c_uint64 * ((len(payload) + 7) // 8))()
        ctypes.memmove(storage, payload, len(payload))
        outer = self.new(b"v", ctypes.cast(storage, ctypes.c_void_p),
                         len(payload), 0, None, None)
        _require(bool(outer), "Host GLib refused a serialized outer variant")
        self.sink(outer)
        inner = None
        printed = None
        try:
            # Check the original, untrusted outer v before unwrapping or printing.
            _require(bool(self.normal(outer)), "A GVariant payload is not in normal form")
            _require(self.size(outer) == len(payload), "GLib changed a payload size")
            address = self.data(outer)
            _require(bool(address) and ctypes.string_at(address, len(payload)) == payload,
                     "GLib did not retain the original serialized payload")
            inner = self.child(outer)
            _require(bool(inner), "Host GLib could not decode a validated variant")
            printed = self.print(inner, 1)
            _require(bool(printed), "Host GLib could not print a validated variant")
            text = ctypes.string_at(printed)
            _require(0 < len(text) <= _MAX_TEXT and not any(c in text for c in (b"\n", b"\r")),
                     "Unsupported GVariant text representation")
            return text.decode("utf-8")
        finally:
            if printed:
                self.free(printed)
            if inner:
                self.unref(inner)
            self.unref(outer)


def _hash(name):
    value = 5381
    for byte in name.encode("ascii"):
        value = (value * 33 + (byte if byte < 128 else byte - 256)) & 0xFFFFFFFF
    return value


def _structure(data, glib):
    _require(isinstance(data, bytes), "A database must be immutable bytes")
    _require(24 <= len(data) <= _MAX_DATABASE, "Empty, truncated or oversized dconf database")
    magic, version, options, root_start, root_end = struct.unpack_from("<8sIIII", data)
    _require(magic == b"GVariant" and version == 0 and options == 0,
             "Unsupported GVDB signature, version or options")
    _require(24 <= root_start < root_end <= len(data) and root_start % 4 == 0,
             "Invalid GVDB root pointer")
    _require(root_end - root_start >= 8, "Truncated GVDB hash header")
    bloom, bucket_count = struct.unpack_from("<II", data, root_start)
    _require(bloom & 0x07FFFFFF == 0, "GVDB bloom filters are not supported")
    _require(0 < bucket_count <= _MAX_ITEMS and
             bucket_count <= (root_end - root_start - 8) // 4,
             "Invalid GVDB bucket count")
    bucket_start = root_start + 8
    item_start = bucket_start + 4 * bucket_count
    remainder = root_end - item_start
    _require(remainder % _ITEM.size == 0, "Truncated GVDB item array")
    count = remainder // _ITEM.size
    _require(0 < count <= _MAX_ITEMS, "Empty or oversized GVDB item array")
    buckets = list(struct.unpack_from(f"<{bucket_count}I", data, bucket_start))
    _require(buckets[0] == 0 and all(0 <= value <= count for value in buckets) and
             all(a <= b for a, b in zip(buckets, buckets[1:])),
             "Invalid GVDB bucket intervals")
    buckets.append(count)
    ranges = [(0, 24, 1), (root_start, root_end, 4)]
    items = []
    roots = []
    for index in range(count):
        value_hash, parent, key_start, key_size, kind, unused, start, end = _ITEM.unpack_from(
            data, item_start + index * _ITEM.size)
        _require(unused == 0 and kind in (ord("L"), ord("v")),
                 "Unsupported GVDB item type or reserved byte")
        _require(key_size > 0 and 24 <= key_start <= len(data) - key_size,
                 "Invalid GVDB key range")
        fragment = data[key_start:key_start + key_size].decode("ascii")
        if parent == _NO_PARENT:
            _require(kind == ord("L") and fragment == "/", "Invalid dconf root directory")
            roots.append(index)
        else:
            _require(parent < count, "GVDB parent index is out of range")
            component = fragment[:-1] if kind == ord("L") else fragment
            _require((kind != ord("L") or fragment.endswith("/")) and
                     _COMPONENT.fullmatch(component) is not None,
                     "Unsupported dconf path component")
        alignment = 4 if kind == ord("L") else 8
        _require(24 <= start < end <= len(data) and start % alignment == 0,
                 "Invalid GVDB item payload range or alignment")
        if kind == ord("L"):
            _require((end - start) % 4 == 0, "Truncated GVDB directory list")
        ranges.extend(((key_start, key_start + key_size, 1), (start, end, alignment)))
        items.append(_Item(value_hash, parent, fragment, kind, start, end))
    _require(len(roots) == 1, "A dconf database must have exactly one root directory")

    # Reconstruct every raw name independently of the reader's tolerant APIs.
    names = [None] * count
    depths = [0] * count
    active = set()
    for index in range(count):
        chain = []
        current = index
        while names[current] is None:
            _require(current not in active, "Cycle in GVDB parent graph")
            active.add(current)
            chain.append(current)
            parent = items[current].parent
            if parent == _NO_PARENT:
                break
            _require(items[parent].kind == ord("L"), "A GVDB parent is not a directory")
            current = parent
        for child in reversed(chain):
            item = items[child]
            if item.parent == _NO_PARENT:
                name = item.fragment
            else:
                name = names[item.parent] + item.fragment
                depths[child] = depths[item.parent] + 1
            _require(len(name) <= _MAX_NAME and depths[child] <= _MAX_DEPTH,
                     "Unsupported dconf path length or depth")
            names[child] = name
            active.remove(child)
    _require(len(set(names)) == count, "Duplicate complete GVDB names")

    children = [[] for _ in range(count)]
    for index, item in enumerate(items):
        value_hash = _hash(names[index])
        bucket = value_hash % bucket_count
        _require(value_hash == item.hash_value and buckets[bucket] <= index < buckets[bucket + 1],
                 "GVDB hash item is not reachable through its bucket")
        if item.parent != _NO_PARENT:
            children[item.parent].append(index)
    listed = {}
    for index, item in enumerate(items):
        if item.kind != ord("L"):
            continue
        length = (item.end - item.start) // 4
        _require(length <= count, "Oversized GVDB directory list")
        indices = struct.unpack_from(f"<{length}I", data, item.start)
        _require(all(child < count for child in indices) and len(set(indices)) == length,
                 "Invalid or duplicate GVDB directory child")
        _require(set(indices) == set(children[index]),
                 "GVDB directory list and raw parent relationships disagree")
        listed[index] = indices
    visited = set()
    pending = [roots[0]]
    while pending:
        index = pending.pop()
        _require(index not in visited, "GVDB directory traversal repeats an item")
        visited.add(index)
        pending.extend(listed.get(index, ()))
    _require(len(visited) == count, "GVDB directory traversal omits raw items")

    # Accept exactly allocated chunks and their zero alignment padding.  Sharing,
    # extra data or alternative layouts are unsupported even if a reader tolerates them.
    cursor = 0
    for start, end, alignment in sorted(ranges):
        _require(start >= cursor, "Overlapping GVDB data ranges")
        _require(start == (cursor + alignment - 1) // alignment * alignment and
                 not any(data[cursor:start]), "Unsupported GVDB gaps or padding")
        cursor = end
    _require(cursor == len(data), "Unreferenced trailing GVDB data")

    raw = {}
    typed = {}
    text_size = 0
    for name, item in zip(names, items):
        if item.kind == ord("v"):
            payload = data[item.start:item.end]
            text = glib.validate(payload)
            text_size += len(text.encode("utf-8"))
            _require(text_size <= _MAX_TEXT, "Oversized dconf text representation")
            raw[name] = payload
            typed[name] = text
    _require(bool(raw), "An existing dconf database must contain values")
    return _Database(typed, raw)


def _parse_dump(data):
    _require(0 < len(data) <= _MAX_TEXT and data.endswith(b"\n") and
             b"\x00" not in data and b"\r" not in data, "Unsupported dconf dump encoding")
    text = data.decode("utf-8")
    result = {}
    groups = set()
    group = None
    group_entries = 0
    for line in text.split("\n"):
        if line == "":
            continue
        if line.startswith("["):
            _require(line.endswith("]"), "Malformed dconf dump group")
            if group is not None:
                _require(group_entries > 0, "Empty dconf dump group")
            label = line[1:-1]
            _require(label == "/" or all(_COMPONENT.fullmatch(part) is not None
                                        for part in label.split("/")),
                     "Unsupported dconf dump group name")
            _require(label not in groups, "Duplicate dconf dump group")
            groups.add(label)
            group = "/" if label == "/" else "/" + label + "/"
            group_entries = 0
            continue
        _require(group is not None, "dconf dump key has no group")
        key, separator, value = line.partition("=")
        _require(separator and _COMPONENT.fullmatch(key) is not None and bool(value),
                 "Malformed dconf dump key or value")
        full_key = group + key
        _require(full_key not in result, "Duplicate complete dconf dump key")
        result[full_key] = value
        group_entries += 1
    _require(bool(result) and group_entries > 0, "Empty dconf dump")
    return result


def _host_uid():
    # fakeroot can intercept getuid(), while a clean-environment child uses the
    # kernel credentials.  /proc reports the latter without that interposition.
    fields = []
    with open("/proc/self/status", encoding="ascii") as source:
        for line in source:
            if line.startswith("Uid:"):
                fields = line.split()[1:]
                break
    _require(len(fields) == 4 and all(field.isdecimal() for field in fields),
             "Cannot establish the host credentials used by dconf")
    identifiers = tuple(map(int, fields))
    _require(len(set(identifiers)) == 1, "Mixed host UID credentials are unsupported")
    return identifiers[0]


def _no_mandatory_profile(uid):
    try:
        (Path("/run/dconf/user") / str(uid)).lstat()
    except FileNotFoundError:
        return
    raise ValueError("A mandatory host dconf profile prevents isolated offline access")


def _private_write(path, data):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(data)


class _Workspace:
    def __init__(self, root):
        self.root = root
        self.uid = _host_uid()
        _no_mandatory_profile(self.uid)
        self.glib = _GLib()
        self.sequence = 0
        self.binary = None
        for candidate in (Path("/usr/bin/dconf"), Path("/bin/dconf")):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                self.binary = candidate.resolve(strict=True)
                break
        _require(self.binary is not None, "The host dconf executable is required")
        locations = {}
        for name in ("home", "config", "cache", "data", "runtime", "config-dirs",
                     "data-dirs", "modules", "tmp"):
            location = root / name
            location.mkdir(mode=0o700)
            locations[name] = str(location)
        # No inherited LD_PRELOAD, fakeroot, D-Bus starter, GSettings, XDG or
        # dconf variables can redirect the subprocess to a live session.
        self.environment = {
            "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "HOME": locations["home"], "XDG_CONFIG_HOME": locations["config"],
            "XDG_CACHE_HOME": locations["cache"], "XDG_DATA_HOME": locations["data"],
            "XDG_RUNTIME_DIR": locations["runtime"],
            "XDG_CONFIG_DIRS": locations["config-dirs"],
            "XDG_DATA_DIRS": locations["data-dirs"], "TMPDIR": locations["tmp"],
            "GIO_USE_VFS": "local", "GIO_MODULE_DIR": locations["modules"],
            "GIO_EXTRA_MODULES": locations["modules"],
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + str(root / "no-session-bus"),
            "DBUS_SYSTEM_BUS_ADDRESS": "unix:path=" + str(root / "no-system-bus"),
        }

    def directory(self):
        self.sequence += 1
        directory = self.root / str(self.sequence)
        directory.mkdir(mode=0o700)
        return directory

    def run(self, arguments, profile):
        _require(arguments[0] in ("compile", "dump") and profile.is_absolute(),
                 "Unsupported offline dconf operation")
        _require(_host_uid() == self.uid, "Host credentials changed during validation")
        _no_mandatory_profile(self.uid)
        environment = dict(self.environment, DCONF_PROFILE=str(profile))
        output = bytearray()
        deadline = time.monotonic() + _COMMAND_TIMEOUT
        process = subprocess.Popen([str(self.binary), *map(str, arguments)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, cwd=self.root, env=environment,
                                   close_fds=True, start_new_session=True)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, "stdout")
                selector.register(process.stderr, selectors.EVENT_READ, "stderr")
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    _require(remaining > 0, "The host dconf operation timed out")
                    for selected, _ in selector.select(remaining):
                        chunk = os.read(selected.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(selected.fileobj)
                        elif selected.data == "stderr":
                            raise ValueError("The host dconf operation emitted diagnostics")
                        else:
                            output.extend(chunk)
                            _require(len(output) <= _MAX_TEXT, "Oversized host dconf output")
            remaining = deadline - time.monotonic()
            _require(remaining > 0, "The host dconf operation timed out")
            _require(process.wait(timeout=remaining) == 0, "The host dconf operation failed")
        except subprocess.TimeoutExpired:
            raise ValueError("The host dconf operation timed out") from None
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()
            process.stderr.close()
        _no_mandatory_profile(self.uid)
        return bytes(output)

    def dump(self, data):
        directory = self.directory()
        database = directory / "database"
        profile = directory / "profile"
        _private_write(database, data)
        _private_write(profile, ("file-db:" + str(database) + "\n").encode("ascii"))
        return self.run(("dump", "/"), profile)

    def compile(self, preserved=None):
        directory = self.directory()
        source = directory / "keyfiles"
        source.mkdir(mode=0o700)
        if preserved is not None:
            _private_write(source / "00-preserved", preserved)
        else:
            _private_write(source / "99-scaling", _OVERRIDE)
        database = directory / "database"
        profile = directory / "profile"
        _private_write(profile, ("file-db:" + str(database) + "\n").encode("ascii"))
        _require(self.run(("compile", database, source), profile) == b"",
                 "The host dconf compiler emitted unexpected output")
        information = database.lstat()
        _require(stat.S_ISREG(information.st_mode) and information.st_nlink == 1 and
                 24 <= information.st_size <= _MAX_DATABASE,
                 "The host dconf compiler did not create an ordinary database")
        return database.read_bytes()

    def checked(self, data):
        database = _structure(data, self.glib)
        dump = self.dump(data)
        exported = _parse_dump(dump)
        _require(len(exported) == len(database.raw) and exported.keys() == database.raw.keys(),
                 "The dconf dump and raw value keys are not a bijection")
        _require(exported == database.typed,
                 "The dconf dump disagrees with validated raw values")
        return database, dump


@contextmanager
def _workspace():
    try:
        # Use an absolute host temporary root, independent of inherited TMPDIR.
        with tempfile.TemporaryDirectory(prefix="gnome-dconf-", dir="/tmp") as directory:
            yield _Workspace(Path(directory))
    except (OSError, UnicodeError, struct.error, ctypes.ArgumentError, OverflowError):
        # Neither private settings nor subprocess stderr are copied into errors.
        raise ValueError("Unable to complete isolated dconf validation") from None


def read_database(data: bytes) -> dict[str, str]:
    """Return the strictly validated key-to-annotated-GVariant-text mapping."""
    with _workspace() as workspace:
        database, _ = workspace.checked(data)
        return dict(database.typed)


def raw_values(data: bytes) -> dict[str, bytes]:
    """Return validated complete outer-v slices, with dump key completeness checked."""
    with _workspace() as workspace:
        database, _ = workspace.checked(data)
        return dict(database.raw)


def scale_database(data: bytes | None) -> bytes:
    """Create or preserve an offline user DB with scaling-factor set to uint32 2.

    None means no prior database.  Empty bytes or an unsupported existing database
    are errors.  A validated database already containing typed uint32 2 is returned
    byte-for-byte.  Changes require an exact original-payload baseline round trip.
    """
    with _workspace() as workspace:
        if data is None:
            result = workspace.compile()
            candidate, _ = workspace.checked(result)
            _require(candidate.typed == {SCALING_KEY: SCALING_VALUE} and
                     candidate.raw == {SCALING_KEY: _SCALING_RAW},
                     "The new dconf database has unexpected values")
            return result
        original, dump = workspace.checked(data)
        if original.typed.get(SCALING_KEY) == SCALING_VALUE:
            _require(original.raw[SCALING_KEY] == _SCALING_RAW,
                     "The existing scaling-factor is not serialized uint32 2")
            return data

        baseline_bytes = workspace.compile(dump)
        baseline, _ = workspace.checked(baseline_bytes)
        _require(baseline.typed == original.typed and baseline.raw == original.raw,
                 "Existing dconf values cannot make a lossless text round trip")

        # Reuse the validated dump text, changing exactly one key.  Keeping one
        # source file avoids dependence on precedence between keyfile fragments.
        replacement = dict(original.typed)
        replacement[SCALING_KEY] = SCALING_VALUE
        groups = {}
        for key, value in sorted(replacement.items()):
            directory, leaf = key.rsplit("/", 1)
            group = directory[1:] if directory else "/"
            groups.setdefault(group, []).append(leaf + "=" + value + "\n")
        changed = "\n".join("[" + group + "]\n" + "".join(values)
                            for group, values in groups.items()).encode("utf-8")
        _require(_parse_dump(changed) == replacement, "Cannot construct a lossless dconf keyfile")
        result = workspace.compile(changed)
        candidate, _ = workspace.checked(result)
        _require(candidate.typed == replacement and candidate.raw.get(SCALING_KEY) == _SCALING_RAW,
                 "The compiled dconf scaling-factor or key inventory is incorrect")
        _require(all(candidate.raw[key] == value for key, value in original.raw.items()
                     if key != SCALING_KEY), "A non-target dconf payload changed")
        return result
