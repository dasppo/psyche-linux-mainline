#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Install Debian KDE or Ubuntu GNOME into a configured arm64 rootfs.

This tool never executes target binaries or package maintainer scripts. Supply
PSYCHE_DESKTOP_USER/UID/GID and optional PSYCHE_DESKTOP_PASSWORD_HASH through the
environment; absent password hashes lock the corresponding account. Root uses
PSYCHE_ROOT_PASSWORD_HASH. Run under the assembler's fakeroot session to preserve
numeric ownership.
"""
import argparse
import ast
import configparser
import json
import os
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath

import desktop_profile
from deb_closure import parse_index
import gnome_user_settings
from verify_kernel_bundle import require


ROOT = Path(__file__).resolve().parents[1]
KDE = desktop_profile.PROFILE_ROOT / "kde"
GNOME = desktop_profile.PROFILE_ROOT / "gnome/ubuntu"
SCHEMA_ROOT = "/usr/share/glib-2.0/schemas"
GNOME_OVERRIDE = "zz_99_psyche.gschema.override"
SLEEP_TARGETS = ("sleep", "suspend", "hibernate", "hybrid-sleep", "suspend-then-hibernate")
GROUPS = ("video", "render", "input", "audio")
USER_UNITS = ("pipewire.service", "pipewire-pulse.service", "wireplumber.service")
LOCKED = ("!", "!!", "*")


def password_field(value):
    if not value:
        return "!"
    require(re.fullmatch(r"\$[A-Za-z0-9][A-Za-z0-9./$=,+_-]*", value) is not None,
            "Password input must be a crypt hash without whitespace or account delimiters")
    return value


def desktop_account(environ=None):
    environ = os.environ if environ is None else environ
    user = environ.get("PSYCHE_DESKTOP_USER", "psyche")
    require(re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user) is not None and
            user not in ("root", "sddm", "gdm", "Debian-gdm", "nobody"), "Invalid regular desktop user name")
    uid = int(environ.get("PSYCHE_DESKTOP_UID", "1000"))
    gid = int(environ.get("PSYCHE_DESKTOP_GID", "1000"))
    require(1000 <= uid < 60000 and 1000 <= gid < 60000,
            "Desktop UID and GID must be regular account IDs (1000..59999)")
    return {"user": user, "uid": uid, "gid": gid, "home": f"/home/{user}",
            "password": password_field(environ.get("PSYCHE_DESKTOP_PASSWORD_HASH", ""))}


def account_records(text, fields):
    result = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        row = line.split(":")
        require(len(row) == fields and row[0] not in result,
                "Malformed or duplicate account record")
        result[row[0]] = row
    return result


def configured_package_errors(text, desktop="kde", distro="debian"):
    """Require configured native packages, including completed trigger state."""
    records = parse_index(text)
    errors = []
    for name, entries in records.items():
        if len(entries) != len({entry.get("Architecture", "") for entry in entries}):
            errors.append(f"duplicate dpkg records: {name}")
        for entry in entries:
            state = entry.get("Status", "")
            if state.endswith((" config-files", " not-installed")):
                continue
            if state != "install ok installed":
                errors.append(f"package not configured: {name} ({state})")
            if entry.get("Architecture") not in ("arm64", "all"):
                errors.append(f"non-arm64 package: {name}")
            if entry.get("Triggers-Pending") or entry.get("Triggers-Awaited"):
                errors.append(f"package triggers unfinished: {name}")
    for name in desktop_profile.packages(desktop, "debian", distro):
        if not any(entry.get("Status") == "install ok installed" and
                   entry.get("Architecture") in ("arm64", "all")
                   for entry in records.get(name, [])):
            errors.append(f"required {distro} {desktop} package missing or unconfigured: {name}")
    return errors


def rootfs_path(path, readlink):
    """Resolve both parent and final symlinks using chroot path semantics."""
    require(path.startswith("/"), "Rootfs paths must be absolute")
    pending = list(PurePosixPath(path).parts)
    parts = []
    followed = 0
    while pending:
        part = pending.pop(0)
        if part in ("/", ".", ""):
            continue
        if part == "..":
            require(bool(parts), "Rootfs path escapes its root")
            parts.pop()
            continue
        candidate = "/" + "/".join((*parts, part))
        target = readlink(candidate)
        if target is None:
            parts.append(part)
        else:
            followed += 1
            require(followed <= 40, "Rootfs symlink loop")
            if target.startswith("/"):
                parts = []
            pending = list(PurePosixPath(target).parts) + pending
    return "/" + "/".join(parts)


class RootTree:
    """Read and write a staged rootfs without following links on the host."""
    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)

    def path(self, path):
        def readlink(candidate):
            file = self.root / candidate.lstrip("/")
            return file.readlink().as_posix() if file.is_symlink() else None
        return self.root / rootfs_path(path, readlink).lstrip("/")

    def read(self, path):
        file = self.path(path)
        return file.read_bytes() if file.is_file() else None

    def stat(self, path):
        file = self.path(path)
        if not file.exists():
            return None
        data = file.stat()
        return stat.S_IMODE(data.st_mode), data.st_uid, data.st_gid

    def link(self, path):
        # Resolve the parent only, so the final symlink remains observable.
        file = self.path(str(PurePosixPath(path).parent)) / PurePosixPath(path).name
        return file.readlink().as_posix() if file.is_symlink() else None

    def children(self, path):
        file = self.path(path)
        metadata = file.stat()
        if stat.S_ISDIR(metadata.st_mode):
            return tuple(sorted(entry.name for entry in file.iterdir()))
        require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1,
                f"Sensor audit refuses special files or hardlinked regular files: {path}")
        return None

    def write(self, path, data, mode=0o644, owner=(0, 0)):
        parent = self.path(str(PurePosixPath(path).parent))
        parent.mkdir(parents=True, exist_ok=True)
        file = parent / PurePosixPath(path).name
        require(not file.is_symlink(), f"Refusing to replace a rootfs symlink: {path}")
        file.write_bytes(data.encode() if isinstance(data, str) else data)
        os.chmod(file, mode)
        os.chown(file, *owner)

    def directory(self, path, mode, owner):
        file = self.path(path)
        file.mkdir(parents=True, exist_ok=True)
        os.chmod(file, mode)
        os.chown(file, *owner)

    def symlink(self, path, target):
        parent = self.path(str(PurePosixPath(path).parent))
        parent.mkdir(parents=True, exist_ok=True)
        file = parent / PurePosixPath(path).name
        if file.is_symlink():
            file.unlink()
        else:
            require(not file.exists(), f"Refusing to replace a regular rootfs file: {path}")
        file.symlink_to(target)
        os.lchown(file, 0, 0)


def text(read, path):
    data = read(path)
    require(data is not None, f"Missing Debian KDE file: {path}")
    return data.decode("utf-8", "strict")


def active_lines(value):
    return "\n".join(line for line in value.splitlines()
                     if line.strip() and not line.lstrip().startswith("#"))



SENSOR_HELPER = "/usr/local/sbin/psyche-sensor-init"
SENSOR_UNITS = ("hexagonrpcd-sdsp.service", "psyche-sensor-init.service")
SENSOR_ROOT = "/usr/share/qcom/sm8250/xiaomi/psyche/sensors"
SENSOR_STATE = (SENSOR_ROOT + "/persist", SENSOR_ROOT + "/registry")
SENSOR_LIBRARIES = ("/usr/lib/libhexagonrpc.so.0.5", "/usr/lib/libssc.so.2")
LIBRARY_DIRS = ("/lib/aarch64-linux-gnu", "/usr/lib/aarch64-linux-gnu",
                "/lib", "/usr/lib", "/usr/local/lib/aarch64-linux-gnu", "/usr/local/lib")
RUNPATH_DIRS = LIBRARY_DIRS + ("/lib/aarch64-linux-gnu/systemd",
    "/usr/lib/aarch64-linux-gnu/systemd", "/lib/systemd", "/usr/lib/systemd")
UNIT_DIRS = ("/etc/systemd/system", "/run/systemd/system",
             "/usr/local/lib/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system")


def sensor_documents():
    documents = {SENSOR_HELPER: (ROOT / "shared/rootfs" / SENSOR_HELPER.lstrip("/")).read_text()}
    for name in (*SENSOR_UNITS, "iio-sensor-proxy.service.d/90-psyche-recovery.conf"):
        path = "/etc/systemd/system/" + name
        documents[path] = (ROOT / "services/systemd" / path.lstrip("/")).read_text()
    documents["/etc/udev/rules.d/00-psyche-fastrpc.rules"] = (
        '# SPDX-License-Identifier: GPL-3.0-only\n'
        'KERNEL=="fastrpc-*", GROUP:="fastrpc", MODE:="0660"\n')
    require(all("SPDX-License-Identifier: GPL-3.0-only" in value
                for value in documents.values()), "Sensor assets must retain their GPL notices")
    return documents


def check_sensor_udev(read, stat_info, children, link_target):
    """Reject final permission assignments preceding the installed final rule.

    Select effective basenames before sorting; do not interpret match conditions.
    External RUN programs and later manual permission changes need live checks.
    """
    own_name = "00-psyche-fastrpc.rules"
    directories = ("/etc/udev/rules.d", "/run/udev/rules.d",
                   "/usr/local/lib/udev/rules.d", "/usr/lib/udev/rules.d",
                   "/lib/udev/rules.d")
    effective = {own_name: directories[0] + "/" + own_name}
    for directory in directories:
        if stat_info(directory) is None:
            continue
        entries = children(directory)
        require(entries is not None, f"udev rules path is not a directory: {directory}")
        for name in entries:
            if name.endswith(".rules"):
                require(re.fullmatch(r"[A-Za-z0-9_.+-]+", name) is not None,
                        f"Unsupported udev rule basename: {directory}/{name}")
                effective.setdefault(name, directory + "/" + name)
    for name in sorted(effective):
        if name >= own_name:
            break
        path = effective[name]
        if rootfs_path(path, link_target) == "/dev/null":
            continue
        require(stat_info(path) is not None and children(path) is None,
                f"Effective udev rule must be regular or a /dev/null mask: {path}")
        document = text(read, path).replace("\\\r\n", " ").replace("\\\n", " ")
        for number, line in enumerate(document.splitlines(), 1):
            if not line.lstrip().startswith("#"):
                require(re.search(r"\b(?:GROUP|MODE)\s*:=", line) is None,
                        f"Earlier udev final permission assignment blocks fastrpc: {path}:{number}")


def sensor_owner(passwd, groups):
    require("fastrpc" in passwd and "fastrpc" in groups,
            "Configured sensor packages must create the fastrpc user and group")
    user, group = passwd["fastrpc"], groups["fastrpc"]
    uid, gid = int(user[2]), int(group[2])
    require(0 < uid < 2**32 - 1 and 0 < gid < 2**32 - 1 and int(user[3]) == gid,
            "fastrpc must have matching non-root numeric user/group IDs")
    require(all(name == "fastrpc" or int(row[2]) != uid for name, row in passwd.items()) and
            all(name == "fastrpc" or int(row[2]) != gid for name, row in groups.items()),
            "fastrpc numeric IDs must not alias another account")
    return uid, gid


def sensor_access(metadata, owner, permission):
    mode, uid, gid = metadata
    shift = 6 if uid == owner[0] else 3 if gid == owner[1] else 0
    return (mode >> shift) & permission == permission


def elf_requirements(data, path, *, runpath_dirs=RUNPATH_DIRS):
    """Read an ELF64 AArch64 dynamic closure without running target code."""
    require(data is not None and len(data) >= 64, f"Missing/truncated sensor ELF: {path}")
    header = struct.unpack_from("<16sHHIQQQIHHHHHH", data)
    require(header[0][:7] == b"\x7fELF\x02\x01\x01" and header[1] in (2, 3) and
            header[2] == 183 and header[3] == 1 and header[8] == 64 and
            header[9] == 56 and 0 < header[10] < 4096,
            f"Sensor runtime must be native ELF64 little-endian AArch64: {path}")
    phoff, phnum = header[5], header[10]
    require(phoff + phnum * 56 <= len(data), f"Truncated ELF program headers: {path}")
    loads, dynamic, interpreters = [], [], []
    for index in range(phnum):
        kind, flags, offset, address, physical, size, memory, alignment = struct.unpack_from(
            "<IIQQQQQQ", data, phoff + index * 56)
        require(offset + size <= len(data) and memory >= size,
                f"ELF segment outside file: {path}")
        if kind == 1:
            loads.append((address, offset, size))
        elif kind == 2:
            dynamic.append(data[offset:offset + size])
        elif kind == 3:
            raw = data[offset:offset + size]
            require(raw.endswith(b"\0") and b"\0" not in raw[:-1],
                    f"Malformed ELF interpreter: {path}")
            interpreters.append(raw[:-1].decode("ascii", "strict"))
    require(len(dynamic) <= 1 and len(interpreters) <= 1,
            f"Ambiguous ELF dynamic/interpreter segments: {path}")
    interpreter = interpreters[0] if interpreters else None
    require(interpreter in (None, "/lib/ld-linux-aarch64.so.1"),
            f"Unsupported sensor ELF interpreter: {path}: {interpreter}")
    tags = []
    if dynamic:
        require(len(dynamic[0]) % 16 == 0, f"Malformed ELF dynamic table: {path}")
        terminated = False
        for offset in range(0, len(dynamic[0]), 16):
            tag, value = struct.unpack_from("<qQ", dynamic[0], offset)
            if tag == 0:
                terminated = True
                break
            tags.append((tag, value))
        require(terminated, f"Unterminated ELF dynamic table: {path}")
    strings = [(tag, value) for tag, value in tags if tag in (1, 15, 29)]
    require(not any(tag in (0x7ffffffd, 0x7fffffff) for tag, value in tags),
            f"ELF auxiliary/filter libraries are outside the offline sensor contract: {path}")
    require(not any(tag == 0x6ffffffb and value & 0x800 for tag, value in tags),
            f"ELF NODEFLIB is outside the sensor search contract: {path}")
    if not strings:
        return interpreter, (), ()
    addresses = [value for tag, value in tags if tag == 5]
    lengths = [value for tag, value in tags if tag == 10]
    require(len(addresses) == len(lengths) == 1 and lengths[0] > 0,
            f"Missing ELF string table: {path}")
    tables = [data[offset + addresses[0] - address:offset + addresses[0] - address + lengths[0]]
              for address, offset, size in loads
              if address <= addresses[0] and addresses[0] + lengths[0] <= address + size]
    require(len(tables) == 1, f"ELF string table is outside a unique load segment: {path}")
    needed, runpath = [], []
    for tag, offset in strings:
        table = tables[0]
        require(offset < len(table) and b"\0" in table[offset:],
                f"Invalid ELF dynamic string: {path}")
        value = table[offset:table.index(b"\0", offset)].decode("ascii", "strict")
        if tag == 15:
            require(not value, f"ELF RPATH is outside the sensor contract: {path}")
        elif tag == 29:
            directories = value.split(":") if value else []
            require(all(directory in runpath_dirs for directory in directories),
                    f"Unsupported absolute sensor RUNPATH: {path}: {value}")
            runpath.extend(directories)
        else:
            require(value and "/" not in value and "musl" not in value and
                    re.fullmatch(r"[A-Za-z0-9_.+-]+", value),
                    f"Unsupported sensor DT_NEEDED: {path}: {value}")
            needed.append(value)
    return interpreter, tuple(needed), tuple(runpath)


def sensor_service_program(read, stat_info, children, link_target, unit, override=None):
    """Resolve main unit and lexically ordered drop-ins before inspecting ExecStart."""
    main_path = None
    if override is not None:
        main_path = UNIT_DIRS[0] + "/" + unit
        value = override
    else:
        for directory in UNIT_DIRS:
            candidate = directory + "/" + unit
            if link_target(candidate) is not None or stat_info(candidate) is not None:
                main_path, value = candidate, read(candidate)
                break
        require(main_path is not None and value is not None,
                f"Missing or masked sensor prerequisite service: {unit}")
        value = value.decode("utf-8", "strict")
    canonical = PurePosixPath(rootfs_path(main_path, link_target)).name if override is None else unit
    scopes = ["service.d"]
    for name in dict.fromkeys((unit, canonical)):
        require(name.endswith(".service"), f"Unsupported sensor unit alias: {unit}: {name}")
        stem = name[:-8]
        for index, char in enumerate(stem):
            if char == "-":
                scope = stem[:index + 1] + ".service.d"
                if scope not in scopes:
                    scopes.append(scope)
        scope = name + ".d"
        if scope not in scopes:
            scopes.append(scope)
    dropins = {}
    for scope in scopes:
        for directory in reversed(UNIT_DIRS):
            folder = directory + "/" + scope
            if stat_info(folder) is None:
                continue
            entries = children(folder)
            require(entries is not None, f"Service drop-in path is not a directory: {folder}")
            for name in entries:
                if name.endswith(".conf"):
                    require(re.fullmatch(r"[A-Za-z0-9_.+-]+", name),
                            f"Unsafe service drop-in name: {folder}/{name}")
                    dropins[name] = folder + "/" + name
    documents = [(value, False)]
    for name in sorted(dropins):
        if rootfs_path(dropins[name], link_target) != "/dev/null":
            documents.append((text(read, dropins[name]), True))
    fields, commands, writable = {}, [], []
    public_dropin_fields = {"ExecStart", "User", "Group", "ProtectSystem", "ReadWritePaths"}
    unmodelled = {
        "EnvironmentFile", "PassEnvironment", "ExecSearchPath", "PAMName",
        "RootDirectory", "RootImage", "RootDirectoryStartOnly", "RootEphemeral",
        "RootImageOptions", "MountImages", "ExtensionImages", "ExtensionDirectories",
        "BindPaths", "BindReadOnlyPaths", "TemporaryFileSystem", "InaccessiblePaths",
        "NoExecPaths", "ExecPaths", "ReadOnlyPaths", "PrivateUsers", "NetworkNamespacePath",
        "JoinsNamespaceOf", "SupplementaryGroups", "ExecStartPre", "ExecStartPost",
        "ExecCondition", "ExecStop", "ExecStopPost",
    }
    for document, is_dropin in documents:
        section = ""
        for line in document.replace("\\\n", " ").splitlines():
            line = line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1]
                continue
            require("=" in line, f"Unparseable sensor unit directive: {unit}: {line}")
            key, value = (item.strip() for item in line.split("=", 1))
            if is_dropin:
                recovery = unit == "iio-sensor-proxy.service" and (
                    (section == "Unit" and (key, value) in (
                        ("StartLimitIntervalSec", "60"), ("StartLimitBurst", "3"))) or
                    (section == "Service" and (key, value) in (
                        ("Restart", "always"), ("RestartSec", "5"))))
                require(recovery or
                        (section == "Unit" and key in ("Description", "Documentation")) or
                        (unit in SENSOR_UNITS and section == "Service" and key in public_dropin_fields),
                        f"Unmodelled sensor service drop-in directive: {unit}: {section}.{key}")
            if section == "Unit" and key not in ("Description", "Documentation", "SourcePath"):
                require("\\" not in value and "psyche-sensor-init.service" not in shlex.split(value),
                        f"Unsupported or circular sensor prerequisite dependency: {unit}: {key}")
            if section != "Service":
                continue
            require(key not in unmodelled or not value,
                    f"Unmodelled sensor service runtime directive: {unit}: {key}")
            if key == "DynamicUser":
                require(value.lower() in ("", "no", "false", "0", "off"),
                        f"Sensor runtime requires stable configured user IDs: {unit}")
            if key == "ReadWritePaths":
                if value:
                    writable.extend(shlex.split(value))
                else:
                    writable.clear()
            if key == "ExecStart":
                if value:
                    commands.append(value)
                else:
                    commands.clear()
            if key == "Environment":
                require(not any(item.split("=", 1)[0].startswith(("LD_", "PYTHON")) or
                                item.split("=", 1)[0] in
                                ("PATH", "GLIBC_TUNABLES", "GCONV_PATH", "LOCPATH")
                                for item in shlex.split(value)),
                        f"Sensor loader/command environment is outside the offline contract: {unit}")
            fields[key] = value
    require(len(commands) == 1, f"Sensor service needs exactly one effective ExecStart: {unit}")
    arguments = shlex.split(commands[0])
    require(arguments and arguments[0].startswith("/") and
            not any(char in arguments[0] for char in ("$", "%")),
            f"Sensor ExecStart needs an absolute literal executable: {unit}")
    if unit == SENSOR_UNITS[0]:
        require(arguments == ["/usr/bin/hexagonrpcd", "-f", "/dev/fastrpc-sdsp", "-d", "sdsp",
                              "-s", "-R", "/usr/share/qcom/sm8250/xiaomi/psyche"] and
                fields.get("User") == fields.get("Group") == "fastrpc",
                "SDSP service must use the public device/domain arguments and fastrpc account")
        require(fields.get("ProtectSystem") == "strict" and len(writable) == 2 and
                set(writable) == {"-" + path for path in SENSOR_STATE},
                "SDSP must retain strict filesystem protection and its two writable sensor subtrees")
        require(fields.get("Type", "simple") == "simple" and
                fields.get("RemainAfterExit", "no").lower() in ("no", "false", "0", "off") and
                fields.get("UMask", "0007") in ("0007", "007", "07", "7"),
                "SDSP must retain its simple service type and group-writable UMask")
    elif unit == SENSOR_UNITS[1]:
        require(arguments == [SENSOR_HELPER] and fields.get("Type") == "oneshot" and
                fields.get("User", "root") in ("", "root", "0") and
                fields.get("Group", "root") in ("", "root", "0"),
                "Sensor initializer must run the public helper as a root oneshot")
    return arguments[0]


def python_builtin_modules(data, path, modules):
    """Prove builtins from defined ELF symbols and the static CPython inittab.

    Only a non-PIE interpreter with file-backed pointers is supported. Symbol
    names alone do not prove registration; unknown layouts fail closed.
    """
    elf_requirements(data, path)
    header = struct.unpack_from("<16sHHIQQQIHHHHHH", data)
    require(header[1] == 2, f"Python builtin registration requires a non-PIE ELF: {path}")
    shoff, shsize, shnum = header[6], header[11], header[12]
    require(shsize == 64 and 0 < shnum < 4096 and shoff + shnum * 64 <= len(data),
            f"Missing/truncated Python ELF section table: {path}")
    sections = [struct.unpack_from("<IIQQQQIIQQ", data, shoff + index * 64)
                for index in range(shnum)]
    loads, dynamic = [], []
    for index in range(header[10]):
        kind, flags, offset, address, _, size, _, _ = struct.unpack_from(
            "<IIQQQQQQ", data, header[5] + index * 56)
        if kind == 1:
            loads.append((address, offset, size, flags))
        elif kind == 2:
            for entry in range(offset, offset + size, 16):
                tag, value = struct.unpack_from("<qQ", data, entry)
                if tag == 0:
                    break
                dynamic.append((tag, value))

    protected = []

    def location(address, size, flags=4):
        matches = [offset + address - start for start, offset, length, mode in loads
                   if mode & flags == flags and start <= address and address + size <= start + length]
        require(size > 0 and len(matches) == 1,
                f"Python builtin data outside a unique load segment: {path}")
        protected.append((address, address + size))
        return matches[0]

    tables = [section for section in sections if section[1] == 11]  # SHT_DYNSYM
    require(len(tables) == 1, f"Missing/ambiguous Python dynamic symbols: {path}")
    symbols = tables[0]
    require(symbols[2] & 2 and symbols[9] == 24 and symbols[5] % 24 == 0 and
            0 < symbols[5] // 24 <= 65536 and symbols[6] < shnum,
            f"Malformed Python dynamic symbol table: {path}")
    strings = sections[symbols[6]]
    require(strings[1] == 3 and strings[2] & 2 and strings[5] > 0,
            f"Malformed Python dynamic string table: {path}")
    for section in (symbols, strings):
        require(location(section[3], section[5]) == section[4],
                f"Python dynamic table does not match its load segment: {path}")
    for tag, expected in ((6, symbols[3]), (11, 24), (5, strings[3]), (10, strings[5])):
        require([value for kind, value in dynamic if kind == tag] == [expected],
                f"Python dynamic table is not used by the interpreter: {path}")
    table = data[strings[4]:strings[4] + strings[5]]
    wanted = {"PyImport_Inittab", *("PyInit_" + module for module in modules)}
    definitions = {}
    for offset in range(symbols[4], symbols[4] + symbols[5], 24):
        name, info, visibility, section, value, size = struct.unpack_from("<IBBHQQ", data, offset)
        end = table.find(b"\0", name)
        require(name < len(table) and end >= name, f"Invalid Python dynamic symbol name: {path}")
        name = table[name:end].decode("ascii", "strict")
        if name not in wanted:
            continue
        require(name not in definitions and info == (0x11 if name == "PyImport_Inittab" else 0x12) and
                visibility == 0 and 0 < section < shnum and size > 0,
                f"Python builtin symbol must be a unique defined global function/object: {path}: {name}")
        definition = sections[section]
        flags = 2 if name == "PyImport_Inittab" else 6  # SHF_ALLOC / SHF_EXECINSTR
        require(definition[1] != 8 and definition[2] & flags == flags and
                definition[3] <= value and value + size <= definition[3] + definition[5],
                f"Python builtin symbol outside its allocated section: {path}: {name}")
        location(value, size, 4 if name == "PyImport_Inittab" else 5)
        definitions[name] = value, size
    require(wanted <= definitions.keys(), f"Missing Python builtin initialization symbols: {path}")
    value, size = definitions["PyImport_Inittab"]
    require(size == 8 and value % 8 == 0, f"Invalid Python builtin table pointer: {path}")
    pointer = struct.unpack_from("<Q", data, location(value, 8))[0]
    require(pointer % 8 == 0, f"Unaligned Python builtin registration table: {path}")
    registered = {}
    for index in range(1024):
        name, initializer = struct.unpack_from("<QQ", data, location(pointer + index * 16, 16))
        if name == 0:
            require(initializer == 0, f"Invalid Python builtin table terminator: {path}")
            break
        offset = location(name, 1)
        end = data.find(b"\0", offset, min(offset + 256, len(data)))
        require(end > offset, f"Invalid Python builtin registration name: {path}")
        location(name, end - offset + 1)
        name = data[offset:end].decode("ascii", "strict")
        require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and name not in registered,
                f"Invalid/duplicate Python builtin registration: {path}: {name}")
        registered[name] = initializer
    else:
        require(False, f"Unterminated Python builtin registration table: {path}")
    require(len({definitions["PyInit_" + module][0] for module in modules}) == len(modules),
            f"Aliased Python builtin initialization symbols: {path}")
    for module in modules:
        require(registered.get(module) == definitions["PyInit_" + module][0],
                f"Python builtin is not registered to its initializer: {path}: {module}")

    def dynamic_value(tag):
        values = [value for kind, value in dynamic if kind == tag]
        require(len(values) <= 1, f"Ambiguous Python relocation metadata: {path}")
        return values[0] if values else None

    require(not any(tag in (17, 18, 19, 35, 36, 37) for tag, value in dynamic),
            f"Unsupported Python REL/RELR relocations: {path}")
    relocations = []
    for address_tag, size_tag, format_tag, expected in ((7, 8, 9, 24), (23, 2, 20, 7)):
        address, size, format_value = map(dynamic_value, (address_tag, size_tag, format_tag))
        if address is None and size is None and format_value is None:
            continue
        require(address is not None and size is not None and format_value == expected and
                size % 24 == 0 and 0 < size // 24 <= 65536,
                f"Malformed Python RELA relocation table: {path}")
        offset = location(address, size)
        for entry in range(offset, offset + size, 24):
            target, info, addend = struct.unpack_from("<QQq", data, entry)
            kind, symbol = info & 0xffffffff, info >> 32
            require(kind in (0, 1024, 1025, 1026, 1027) and symbol < symbols[5] // 24,
                    f"Unsupported Python builtin relocation type: {path}")
            if kind == 0:
                continue
            width = struct.unpack_from("<Q", data, symbols[4] + symbol * 24 + 16)[0] if kind == 1024 else 8
            require(width > 0, f"Invalid Python COPY relocation size: {path}")
            relocations.append((target, target + width))
    require(not any(start < high and low < end for start, end in relocations for low, high in protected),
            f"Relocation can overwrite Python builtin evidence: {path}")
    return set(modules)


def check_python_collections_abc_alias(source, path):
    """Recognize CPython's direct alias initialization without importing it."""
    message = f"Unsupported Python collections.abc alias initialization: {path}"
    try:
        tree = ast.parse(source, filename=path)
    except (SyntaxError, UnicodeError, ValueError) as error:
        raise ValueError(message) from error
    expected = ast.parse("import _collections_abc\nimport sys as _sys\n"
                         "_sys.modules['collections.abc'] = _collections_abc\n"
                         "abc = _collections_abc\n").body
    shape = [ast.dump(node) for node in expected]
    matches = [tree.body[index:index + len(shape)]
               for index in range(len(tree.body) - len(shape) + 1)
               if [ast.dump(node) for node in tree.body[index:index + len(shape)]] == shape]
    require(len(matches) == 1, message)
    allowed = {node for statement in matches[0] for node in ast.walk(statement)}
    names = {"_collections_abc", "_sys", "abc"}
    # A matching snippet inside a conditional or a later overwritten alias is
    # insufficient. Refuse other bindings and other uses of this module registry.
    for node in ast.walk(tree):
        if node in allowed:
            continue
        require(not (isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
                     and node.id in names), message)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            bound = {alias.asname or alias.name.split(".", 1)[0] for alias in node.names}
            require(not bound.intersection(names | {"*"}), message)
        binding = node.arg if isinstance(node, ast.arg) else getattr(node, "name", None)
        require(binding not in names and getattr(node, "rest", None) not in names, message)
        require(not (isinstance(node, ast.Attribute) and node.attr == "modules" and
                     isinstance(node.value, ast.Name) and node.value.id == "_sys"), message)


def sensor_python_extensions(read, stat_info, link_target, children, runtime_parents, owner):
    target = link_target("/usr/bin/python3")
    require(target is not None and re.fullmatch(r"python3\.[0-9]+", PurePosixPath(target).name),
            "Configured Python 3 must link to its versioned native interpreter")
    version = PurePosixPath(target).name
    program = "/usr/bin/" + version
    runtime_parents("/usr/bin/python3")
    runtime_parents(program)
    require(read("/usr/bin/python3") == read(program) and read(program) is not None,
            "Python launcher does not resolve to its versioned native interpreter")
    stdlib = "/usr/lib/" + version
    modules = (
        "os.py", "stat.py", "posixpath.py", "genericpath.py", "abc.py", "io.py",
        "_collections_abc.py", "_weakrefset.py", "_sitebuiltins.py", "site.py",
        "subprocess.py", "selectors.py", "signal.py", "threading.py", "locale.py",
        "contextlib.py", "types.py", "warnings.py", "functools.py", "operator.py",
        "reprlib.py", "enum.py", "copyreg.py", "weakref.py", "keyword.py", "codecs.py",
        "encodings/__init__.py", "encodings/aliases.py", "encodings/utf_8.py",
        "collections/__init__.py", "re/__init__.py", "re/_compiler.py", "re/_parser.py",
        "re/_constants.py", "re/_casefix.py")
    abc_path = stdlib + "/collections/abc.py"
    alias = stat_info(abc_path) is None and link_target(abc_path) is None
    if not alias:
        modules += ("collections/abc.py",)
    for module in modules:
        path = stdlib + "/" + module
        runtime_parents(path)
        metadata = stat_info(path)
        require(metadata is not None and children(path) is None and read(path) is not None and
                sensor_access(metadata, owner, 4), f"Missing/unreadable Python sensor module: {path}")
    if alias:
        path = stdlib + "/collections/__init__.py"
        check_python_collections_abc_alias(read(path), path)
    folder = stdlib + "/lib-dynload"
    runtime_parents(folder + "/probe")
    entries = children(folder)
    require(entries is not None, f"Missing Python native module directory: {folder}")
    suffix = ".cpython-" + version.removeprefix("python").replace(".", "") + "-aarch64-linux-gnu.so"
    modules = ("_posixsubprocess", "fcntl", "select", "math")
    missing = tuple(module for module in modules if module + suffix not in entries)
    builtins = set()
    if missing:
        try:
            builtins = python_builtin_modules(read(program), program, missing)
        except ValueError as error:
            raise ValueError(f"Missing Python native sensor module or verified builtin: "
                             f"{folder}/{missing[0] + suffix}: {error}") from error
    extensions = []
    for module in modules:
        if module in builtins:
            continue
        name = module + suffix
        require(name in entries, f"Missing Python native sensor module: {folder}/{name}")
        extensions.append(folder + "/" + name)
    return program, tuple(extensions)


def check_sensor_base(read, stat_info, children, link_target, passwd, groups):
    """Check static runtime inputs, not symbol versions, dlopen or live readiness.

    Only the explicit library directories below are supported; ld.so.cache-only
    paths, symbol resolution and external permission changes need live checks.
    """
    require(children is not None and link_target is not None,
            "Sensor audit requires directory/type and root-relative symlink callbacks")
    check_sensor_udev(read, stat_info, children, link_target)
    owner = sensor_owner(passwd, groups)
    traversable = set()

    def runtime_parents(path):
        def readlink(candidate):
            parent = str(PurePosixPath(candidate).parent)
            if parent not in traversable:
                metadata = stat_info(parent)
                require(metadata is not None and children(parent) is not None and
                        sensor_access(metadata, owner, 1),
                        f"Sensor runtime directory is not traversable by fastrpc: {parent} (for {path})")
                traversable.add(parent)
            return link_target(candidate)
        rootfs_path(path, readlink)

    assets = sensor_documents()
    programs = {"/usr/bin/python3", "/usr/bin/systemctl", "/usr/bin/gdbus", "/usr/bin/qrtr-lookup"}
    for unit in ("iio-sensor-proxy.service", "polkit.service", "qrtr-ns.service", "dbus.service",
                 *SENSOR_UNITS):
        override = assets.get("/etc/systemd/system/" + unit)
        program = sensor_service_program(read, stat_info, children, link_target, unit, override)
        if program != SENSOR_HELPER:
            programs.add(program)
    python, extensions = sensor_python_extensions(
        read, stat_info, link_target, children, runtime_parents, owner)
    programs.add(python)
    overlays = {}
    for path in SENSOR_LIBRARIES:
        runtime_parents(path)
        data = read(path)
        require(data is not None, f"Missing external sensor runtime library: {path}")
        overlays["libhexagonrpc" if "libhexagonrpc" in path else "libssc"] = data
    pending = list(programs) + list(SENSOR_LIBRARIES) + list(extensions) + ["/lib/ld-linux-aarch64.so.1"]
    for directory in LIBRARY_DIRS:
        for name in ("libhexagonrpc.so", "libhexagonrpc.so.0", "libhexagonrpc.so.0.5",
                     "libssc.so", "libssc.so.2"):
            candidate = directory + "/" + name
            if stat_info(candidate) is not None:
                pending.append(candidate)
    seen = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        runtime_parents(path)
        metadata = stat_info(path)
        require(metadata is not None and children(path) is None and
                sensor_access(metadata, owner, 5 if path in programs or path == "/lib/ld-linux-aarch64.so.1" else 4),
                f"Missing or inaccessible native sensor runtime: {path}")
        data = read(path)
        basename = PurePosixPath(path).name
        for prefix, expected in overlays.items():
            if basename.startswith(prefix + ".so"):
                require(data == expected, f"Sensor library candidates disagree with the external overlay: {path}")
        interpreter, needed, runpath = elf_requirements(data, path)
        if path in programs:
            require(interpreter == "/lib/ld-linux-aarch64.so.1",
                    f"Sensor executable must use the native glibc interpreter: {path}")
        if interpreter:
            pending.append(interpreter)
        for name in needed:
            candidates = [directory + "/" + name for directory in (*runpath, *LIBRARY_DIRS)
                          if stat_info(directory + "/" + name) is not None]
            require(candidates, f"Unresolved native sensor dependency: {path}: {name}")
            pending.extend(candidates)


def sensor_state_entries(stat_info, link_target, children, owner):
    """Plan every writable state inode before the installer performs any write."""
    require(children is not None, "Sensor state audit requires directory/type inspection")
    parent = PurePosixPath(SENSOR_ROOT)
    while True:
        path = str(parent)
        metadata = stat_info(path)
        require(link_target(path) is None and metadata is not None and children(path) is not None and
                sensor_access(metadata, owner, 1),
                f"Sensor state ancestor must be a traversable nonsymlink directory: {path}")
        if path == "/":
            break
        parent = parent.parent
    require(stat_info(SENSOR_STATE[0]) is not None, "Sensor persist state is missing")
    pending = []
    for root in SENSOR_STATE:
        if stat_info(root) is not None or link_target(root) is not None:
            require(link_target(root) is None and children(root) is not None,
                    f"Sensor state root must be a nonsymlink directory: {root}")
            pending.append(root)
    legacy = SENSOR_STATE[0] + "/registry"
    require((link_target(legacy) is None and stat_info(legacy) is not None and children(legacy) is not None) or
            (link_target(SENSOR_STATE[1]) is None and stat_info(SENSOR_STATE[1]) is not None and
             children(SENSOR_STATE[1]) is not None), "Sensor registry directory is missing")
    entries = []
    while pending:
        path = pending.pop()
        require(link_target(path) is None, f"Sensor state must not contain symlinks: {path}")
        metadata = stat_info(path)
        require(metadata is not None, f"Sensor state disappeared during preflight: {path}")
        names = children(path)
        entries.append((path, metadata[0] | (0o700 if names is not None else 0o600)))
        if names is not None:
            for name in names:
                require(name not in (".", "..") and re.fullmatch(r"[A-Za-z0-9_.+@=-]+", name),
                        f"Unsafe sensor state name: {path}/{name}")
                pending.append(path + "/" + name)
    return tuple(entries)


def audit_sensor_state(stat_info, link_target, children, owner):
    for path, mode in sensor_state_entries(stat_info, link_target, children, owner):
        require(stat_info(path) == (mode, *owner),
                f"Sensor state must preserve modes and be writable by fastrpc: {path}")


def check_base(read, stat_info, children=None, link_target=None, desktop="kde", distro="debian"):
    import distro_profile
    profile = distro_profile.validate_desktop(distro, desktop)
    require(desktop != "console", "A graphical profile is required")
    codename = {("debian", "kde"): "trixie", ("ubuntu", "gnome"): "stonking"}[(distro, desktop)]
    release = dict(line.split("=", 1) for line in text(read, "/etc/os-release").splitlines()
                   if "=" in line and not line.lstrip().startswith("#"))
    base_label = "Debian Trixie" if distro == "debian" else "Ubuntu Stonking"
    require(release.get("ID", "").strip("\"'") == distro and
            release.get("VERSION_CODENAME", "").strip("\"'") == codename,
            f"{desktop} requires a {base_label} base")
    errors = configured_package_errors(text(read, "/var/lib/dpkg/status"), desktop, distro)
    require(not errors, f"{distro} {desktop} needs a fully configured arm64 base: " + "; ".join(errors))
    session = text(read, "/usr/share/wayland-sessions/" + profile["session"])
    if desktop == "kde":
        require(re.search(r"^Exec=.*(?:^|[ /])startplasma-wayland(?:\s|$)", session, re.M),
                "Debian Plasma session does not start startplasma-wayland")
        programs = ("/usr/bin/startplasma-wayland", "/usr/bin/kwin_wayland", "/usr/bin/sddm")
        pam_names = ("sddm", "sddm-autologin")
        require("X-KDE-Wayland-VirtualKeyboard=true" in
                text(read, "/usr/share/applications/com.github.maliit.keyboard.desktop"),
                "Maliit Wayland keyboard desktop entry is missing")
    else:
        require(re.search(r"^Exec=/usr/bin/gnome-session\s+--session=ubuntu\s*$", session, re.M),
                "Ubuntu Wayland session does not start the Ubuntu GNOME session")
        require("[GNOME Session]" in text(read, "/usr/share/gnome-session/sessions/ubuntu.session"),
                "Ubuntu GNOME session definition is missing")
        programs = ("/usr/bin/gnome-session", "/usr/bin/gnome-shell", "/usr/sbin/gdm3",
                    "/usr/bin/busctl", "/usr/bin/wpctl")
        pam_names = ("gdm-password", "gdm-autologin")
        for path in ("/usr/lib/systemd/user/org.gnome.Shell@.service",
                     "/usr/lib/systemd/user/gnome-session@ubuntu.target.d/ubuntu.session.conf"):
            require(stat_info(path) is not None, f"Missing Ubuntu GNOME session unit: {path}")
        require(re.search(r"^ExecStart=/usr/sbin/gdm3\s*$",
                          active_lines(text(read, "/usr/lib/systemd/system/gdm.service")), re.M),
                "GDM unit does not launch the native Ubuntu display manager")
    for path in programs:
        metadata = stat_info(path)
        require(metadata is not None and metadata[0] & 0o111, f"Missing desktop executable: {path}")
        if desktop == "gnome":
            # Ubuntu GNOME Shell links Mutter and its own private libraries.
            # Keep these paths out of the sensor and other program contracts.
            runpath_dirs = RUNPATH_DIRS
            if path == "/usr/bin/gnome-shell":
                runpath_dirs += ("/usr/lib/aarch64-linux-gnu/mutter-51", "/usr/lib/gnome-shell")
            interpreter, _, _ = elf_requirements(read(path), path, runpath_dirs=runpath_dirs)
            require(interpreter == "/lib/ld-linux-aarch64.so.1",
                    f"Desktop executable must use the native glibc interpreter: {path}")
    require("pam_systemd.so" in active_lines(text(read, "/etc/pam.d/common-session")),
            "PAM common-session does not create logind sessions")
    for name in pam_names:
        path = "/etc/pam.d/" + name
        require(re.search(r"^\s*@include\s+common-session\s*$", active_lines(text(read, path)), re.M),
                f"Display manager PAM does not include common-session: {path}")
    require(stat_info("/usr/lib/aarch64-linux-gnu/security/pam_systemd.so") is not None,
            "pam_systemd module is missing")
    for path in (f"/usr/lib/systemd/system/{profile['service']}.service",
                 "/usr/lib/systemd/system/systemd-logind.service",
                 "/usr/lib/aarch64-linux-gnu/libEGL_mesa.so.0",
                 "/usr/lib/aarch64-linux-gnu/libgbm.so.1",
                 "/usr/lib/aarch64-linux-gnu/libinput.so.10"):
        require(stat_info(path) is not None, f"Missing desktop runtime: {path}")
    passwd = account_records(text(read, "/etc/passwd"), 7)
    groups = account_records(text(read, "/etc/group"), 4)
    expected = profile["daemon_account"]
    name = expected["user"]
    require(name in passwd and name in groups,
            f"Configured {expected['managed_by']} package must create its own daemon account")
    daemon = passwd[name]
    require(0 < int(daemon[2]) < 1000 and daemon[3] == groups[name][2] and
            daemon[5] == expected["home"] and
            daemon[6] in ("/bin/false", "/usr/sbin/nologin", "/sbin/nologin"),
            f"{name} daemon account differs from the {distro} package contract")
    require(all(name in groups for name in GROUPS),
            "Configured udev/audio packages must provide video/render/input/audio groups")
    for path in ("/usr/lib/systemd/system/user@.service",
                 "/usr/lib/systemd/system/user-runtime-dir@.service",
                 "/usr/lib/systemd/system/systemd-user-sessions.service",
                 "/usr/lib/systemd/user/dbus.socket",
                 *(("/usr/share/sddm/themes/breeze/metadata.desktop",) if desktop == "kde" else ())):
        require(stat_info(path) is not None, f"Missing desktop session runtime: {path}")
    check_sensor_base(read, stat_info, children, link_target, passwd, groups)
    return passwd, groups


def compile_gnome_schemas(read, stat_info, children):
    """Compile with the host GLib, never by executing an ARM64 rootfs program."""
    compiler = shutil.which("glib-compile-schemas")
    inspector = shutil.which("gsettings")
    require(compiler is not None and inspector is not None,
            "Ubuntu GNOME needs host glib-compile-schemas and gsettings")
    require(children is not None and stat_info(SCHEMA_ROOT) is not None,
            "Ubuntu GNOME GSettings schemas are missing")
    names = children(SCHEMA_ROOT)
    require(names is not None, "GSettings schema source path must be a directory")
    overrides = (GNOME / GNOME_OVERRIDE).read_text()
    defaults = configparser.ConfigParser(interpolation=None)
    defaults.read_string(overrides)
    with tempfile.TemporaryDirectory(prefix="psyche-gsettings-") as temporary:
        directory = Path(temporary)
        schemas = set()
        for name in names:
            if not name.endswith((".gschema.xml", ".enums.xml", ".gschema.override")):
                continue
            require(PurePosixPath(name).name == name, "Invalid GSettings source name")
            path = SCHEMA_ROOT + "/" + name
            require(children(path) is None, f"GSettings source must be a regular file: {path}")
            data = read(path)
            require(data is not None, f"Missing GSettings source: {path}")
            if name.endswith(".gschema.xml"):
                try:
                    schemas.update(node.get("id") for node in ET.fromstring(data).findall("schema"))
                except ET.ParseError as error:
                    raise ValueError(f"Invalid GSettings schema XML: {path}: {error}") from error
            (directory / name).write_bytes(data)
        # GLib --strict rejects unknown keys but silently skips absent schemas.
        for schema in defaults.sections():
            require(schema in schemas, f"Required GNOME GSettings schema is missing: {schema}")
        (directory / GNOME_OVERRIDE).write_text(overrides)
        completed = subprocess.run([compiler, "--strict", str(directory)], capture_output=True)
        require(completed.returncode == 0, "Cannot compile GNOME defaults: " +
                completed.stderr.decode("utf-8", "replace").strip())
        cache = directory / "gschemas.compiled"
        require(cache.is_file(), "No compiled GNOME schemas were produced")
        # Desktop-specific defaults have precedence over generic overrides even
        # when they came from an earlier file. Query the compiled cache in both
        # Ubuntu and GDM contexts, using only a process-local memory backend.
        for context in ("ubuntu:GNOME", "GNOME-Greeter:GNOME"):
            environment = {**os.environ, "GSETTINGS_BACKEND": "memory",
                           "XDG_CURRENT_DESKTOP": context, "LC_ALL": "C"}
            for schema in defaults.sections():
                result = subprocess.run([inspector, "--schemadir", str(directory),
                                         "list-recursively", schema], env=environment,
                                        capture_output=True, text=True)
                require(result.returncode == 0, f"Cannot read compiled GNOME defaults: {schema}: " +
                        result.stderr.strip())
                values = {}
                for line in result.stdout.splitlines():
                    fields = line.split(None, 2)
                    if len(fields) == 3 and fields[0] == schema:
                        values[fields[1]] = fields[2].removeprefix("uint32 ").removeprefix("@as ")
                for key, expected in defaults[schema].items():
                    require(values.get(key) == expected,
                            f"GNOME default is overridden for {context}: {schema} {key}")
        return cache.read_bytes()


def sddm_settings(account):
    return ("[General]\nDisplayServer=wayland\nInputMethod=\n\n"
            "[Theme]\nCurrent=breeze\n\n"
            "[Wayland]\nCompositorCommand=/usr/bin/kwin_wayland --drm --no-lockscreen "
            "--no-global-shortcuts --locale1\n\n"
            f"[Autologin]\nUser={account['user']}\nSession=plasma.desktop\nRelogin=false\n")


def mtp_settings(account):
    value = (ROOT / "shared/rootfs/etc/umtprd/umtprd.conf").read_text()
    value = value.replace("default_uid 1000", f"default_uid {account['uid']}")
    value = value.replace("default_gid 1000", f"default_gid {account['gid']}")
    value = value.replace("/home/psyche/", account["home"] + "/")
    return value.replace("uid (1000)", f"uid ({account['uid']})")


def desktop_documents(account, desktop="kde", distro="debian"):
    if desktop == "gnome":
        return gnome_documents(account)
    documents = {
        "/etc/psyche-desktop-profile.json": json.dumps(
            desktop_profile.manifest("kde", "debian"), indent=2, sort_keys=True) + "\n",
        "/etc/psyche-desktop.conf": ("desktop=kde\nsession=plasma.desktop\n"
                                      "display_manager=sddm\nservice=sddm\ninit_system=systemd\n"),
        "/etc/sddm.conf": sddm_settings(account),
        "/etc/X11/default-display-manager": "/usr/bin/sddm\n",
        "/etc/systemd/system/sddm.service.d/90-psyche.conf": (
            "[Unit]\nRequires=systemd-logind.service\n"
            "After=systemd-logind.service systemd-user-sessions.service\n"),
        "/etc/systemd/logind.conf.d/90-psyche.conf": (
            "[Login]\nHandlePowerKey=ignore\nHandlePowerKeyLongPress=ignore\n"
            "HandleSuspendKey=ignore\nHandleLidSwitch=ignore\nIdleAction=ignore\n"),
        "/etc/umtprd/umtprd.conf": mtp_settings(account),
    }
    for basename in ("kwinrc", "powerdevilrc", "kscreenlockerrc", "kwinoutputconfig.json"):
        source = KDE / "debian/kwinrc" if basename == "kwinrc" else KDE / basename
        for prefix in ("/etc/skel", account["home"]):
            documents[f"{prefix}/.config/{basename}"] = source.read_text()
    for prefix in ("/etc/skel", account["home"]):
        documents[f"{prefix}/.config/plasma-workspace/env/10-psyche-virtual-keyboard.sh"] = (
            "#!/bin/sh\n# SPDX-License-Identifier: GPL-3.0-only\nexport KWIN_IM_SHOW_ALWAYS=1\n")
    documents.update(sensor_documents())
    return documents



def gnome_documents(account):
    documents = {
        "/etc/psyche-desktop-profile.json": json.dumps(
            desktop_profile.manifest("gnome", "debian", "ubuntu"), indent=2, sort_keys=True) + "\n",
        "/etc/psyche-desktop.conf": ("desktop=gnome\nsession=ubuntu.desktop\n"
                                     "display_manager=gdm3\nservice=gdm\ninit_system=systemd\n"),
        "/etc/gdm3/custom.conf": ("[daemon]\nAutomaticLoginEnable=true\n"
                                  f"AutomaticLogin={account['user']}\n"
                                  "FallbackSession=ubuntu\nXorgEnable=false\n"),
        "/etc/X11/default-display-manager": "/usr/sbin/gdm3\n",
        "/etc/systemd/system/gdm.service.d/90-psyche.conf": (
            "[Unit]\nRequires=systemd-logind.service\n"
            "After=systemd-logind.service systemd-user-sessions.service\n"),
        "/etc/systemd/logind.conf.d/90-psyche.conf": (
            "[Login]\nHandlePowerKey=ignore\nHandlePowerKeyLongPress=ignore\n"
            "HandleSuspendKey=ignore\nHandleLidSwitch=ignore\nIdleAction=ignore\n"),
        "/etc/umtprd/umtprd.conf": mtp_settings(account),
        SCHEMA_ROOT + "/" + GNOME_OVERRIDE: (GNOME / GNOME_OVERRIDE).read_text(),
    }
    documents.update(sensor_documents())
    return documents


def user_directories(home, desktop="kde"):
    if desktop == "gnome":
        return (home, home + "/MTP", home + "/Pictures", home + "/.config")
    return (home, home + "/MTP", home + "/Pictures", home + "/.config",
            home + "/.config/plasma-workspace", home + "/.config/plasma-workspace/env")


def desktop_links(desktop="kde"):
    manager = "gdm" if desktop == "gnome" else "sddm"
    links = {
        "/etc/systemd/system/default.target": "/usr/lib/systemd/system/graphical.target",
        "/etc/systemd/system/display-manager.service": f"/usr/lib/systemd/system/{manager}.service",
    }
    if desktop == "gnome":
        for name in SLEEP_TARGETS:
            links[f"/etc/systemd/system/{name}.target"] = "/dev/null"
        for name in ("org.gnome.SettingsDaemon.Wwan.service",
                     "org.gnome.SettingsDaemon.Wwan.target"):
            links[f"/etc/systemd/user/{name}"] = "/dev/null"
    for unit in USER_UNITS:
        links[f"/etc/systemd/user/default.target.wants/{unit}"] = f"/usr/lib/systemd/user/{unit}"
    for unit in SENSOR_UNITS:
        links[f"/etc/systemd/system/multi-user.target.wants/{unit}"] = f"/etc/systemd/system/{unit}"
    return links


def write_accounts(tree, path, rows):
    metadata = tree.stat(path)
    require(metadata is not None, f"Missing account database: {path}")
    tree.write(path, "".join(":".join(row) + "\n" for row in rows.values()),
               metadata[0], metadata[1:])


def update_shadow(tree, user, password):
    rows = account_records(text(tree.read, "/etc/shadow"), 9)
    row = rows.get(user, [user, "!", "", "0", "99999", "7", "", "", ""])
    row[1:3] = [password, str(int(time.time() // 86400))]
    rows[user] = row
    write_accounts(tree, "/etc/shadow", rows)


def install(rootfs, desktop, environ=None, distro="debian"):
    """Install into an exclusively owned offline tree, with no live home mounts."""
    import distro_profile
    profile = distro_profile.validate_desktop(distro, desktop)
    environ = os.environ if environ is None else environ
    tree = RootTree(rootfs)
    root_hash = password_field(environ.get("PSYCHE_ROOT_PASSWORD_HASH", ""))
    require("root" in account_records(text(tree.read, "/etc/passwd"), 7), "Root account is absent")
    if desktop == "console":
        update_shadow(tree, "root", root_hash)
        return
    account = desktop_account(environ)
    passwd, groups = check_base(tree.read, tree.stat, tree.children, tree.link, desktop, distro)
    sensor_ids = sensor_owner(passwd, groups)
    sensor_plan = sensor_state_entries(tree.stat, tree.link, tree.children, sensor_ids)
    user, uid, gid, home = (account[key] for key in ("user", "uid", "gid", "home"))
    for name, row in passwd.items():
        require(name == user or int(row[2]) != uid, "Desktop UID is already owned by another user")
    for name, row in groups.items():
        require(name == user or int(row[2]) != gid, "Desktop GID is already owned by another group")
    if user in passwd:
        row = passwd[user]
        require(row[1] == "x" and (int(row[2]), int(row[3]), row[5]) == (uid, gid, home),
                "Existing desktop account does not match the requested shadow/UID/GID/home")
        require(row[6] in ("/bin/bash", "/bin/sh"), "Desktop user has no login shell")
    else:
        shell = "/bin/bash" if tree.stat("/bin/bash") else "/bin/sh"
        passwd[user] = [user, "x", str(uid), str(gid), "Desktop user", home, shell]
    shell = tree.stat(passwd[user][6])
    require(shell is not None and shell[0] & 0o111, "Desktop login shell is not executable")
    for path in user_directories(home, desktop):
        require(tree.path(path) == tree.root / path.lstrip("/"),
                f"Desktop directory must not be a symlink: {path}")
    documents = desktop_documents(account, desktop, distro)
    if desktop == "gnome":
        documents[SCHEMA_ROOT + "/gschemas.compiled"] = compile_gnome_schemas(
            tree.read, tree.stat, tree.children)
    links = desktop_links(desktop)
    for path in documents:
        require(tree.link(path) is None, f"Desktop settings must not be a symlink: {path}")
        if tree.stat(path) is not None:
            require(tree.children(path) is None, f"Desktop settings must be regular files: {path}")
    for path, target in links.items():
        require(tree.link(path) is not None or tree.stat(path) is None,
                f"Refusing to replace a regular rootfs file: {path}")
        require(target == "/dev/null" or target in documents or tree.stat(target) is not None,
                f"Missing desktop unit: {target}")
    require(user not in groups or int(groups[user][2]) == gid,
            "Existing desktop group has a different GID")
    settings_plan = None
    if desktop == "gnome":
        settings_plan = gnome_user_settings.preflight(
            tree.read, tree.stat, tree.link, tree.children, account)
    groups.setdefault(user, [user, "x", str(gid), ""])
    for group in GROUPS:
        members = set(filter(None, groups[group][3].split(",")))
        members.add(user)
        groups[group][3] = ",".join(sorted(members))
    gshadow = account_records(text(tree.read, "/etc/gshadow"), 4)
    for name in (user, *GROUPS):
        gshadow.setdefault(name, [name, "!", "", ""])[3] = groups[name][3]
    for path, mode in sensor_plan:
        file = tree.path(path)
        os.chown(file, *sensor_ids)
        os.chmod(file, mode)
    write_accounts(tree, "/etc/passwd", passwd)
    write_accounts(tree, "/etc/group", groups)
    write_accounts(tree, "/etc/gshadow", gshadow)
    update_shadow(tree, "root", root_hash)
    update_shadow(tree, user, account["password"])
    for path in user_directories(home, desktop):
        existing = tree.stat(path)
        if existing is None:
            tree.directory(path, 0o755, (uid, gid))
        else:
            require(tree.path(path).is_dir() and existing[0] & 0o700 == 0o700 and
                    existing[1:] == (uid, gid), f"Existing desktop directory has wrong ownership or mode: {path}")
    for path, data in documents.items():
        personal = path.startswith(home + "/")
        if personal and tree.read(path) is not None:
            continue
        owner = (uid, gid) if personal else (0, 0)
        mode = 0o755 if path == SENSOR_HELPER or path.endswith(".sh") else (0o600 if personal else 0o644)
        tree.write(path, data, mode, owner)
    if settings_plan is not None:
        gnome_user_settings.apply(rootfs, settings_plan)
    expected = profile["daemon_account"]
    daemon = passwd[expected["user"]]
    tree.directory(expected["home"], 0o750, (int(daemon[2]), int(daemon[3])))
    for path, target in links.items():
        require(target == "/dev/null" or tree.stat(target) is not None, f"Missing desktop unit: {target}")
        tree.symlink(path, target)
    if desktop == "gnome":
        audit_desktop(tree.read, tree.stat, tree.link, account,
                      environ.get("PSYCHE_ROOT_PASSWORD_HASH", ""),
                      tree.children, desktop, distro)


def audit_desktop(read, stat_info, link_target, account, root_password_hash="", children=None,
                  desktop="kde", distro="debian"):
    """Use identical requirements for a staged tree and an image readback."""
    passwd, groups = check_base(read, stat_info, children, link_target, desktop, distro)
    audit_sensor_state(stat_info, link_target, children, sensor_owner(passwd, groups))
    user, uid, gid, home = (account[key] for key in ("user", "uid", "gid", "home"))
    row = passwd.get(user)
    require(row is not None and row[1] == "x" and
            (int(row[2]), int(row[3]), row[5]) == (uid, gid, home) and
            row[6] in ("/bin/bash", "/bin/sh"), "Desktop account UID/GID/home/shell mismatch")
    shell = stat_info(row[6])
    require(shell is not None and shell[0] & 0o111, "Desktop login shell is not executable")
    require(user in groups and int(groups[user][2]) == gid,
            "Desktop primary group differs from the requested GID")
    require(all(user in groups[name][3].split(",") for name in GROUPS),
            "Desktop user lacks video/render/input/audio permissions")
    gshadow = account_records(text(read, "/etc/gshadow"), 4)
    require(all(name in gshadow and gshadow[name][3] == groups[name][3]
                for name in (user, *GROUPS)), "Desktop group and gshadow membership differ")
    shadows = account_records(text(read, "/etc/shadow"), 9)
    for name, expected in ((user, account["password"]),
                           ("root", password_field(root_password_hash))):
        actual = shadows.get(name, ["", ""])[1]
        require(actual == expected or expected == "!" and actual in LOCKED,
                f"{name} shadow password differs from the requested account policy")
    for path in user_directories(home, desktop):
        metadata = stat_info(path)
        require(link_target(path) is None and metadata is not None and
                metadata[0] & 0o700 == 0o700 and metadata[1:] == (uid, gid),
                f"Desktop directory has the wrong type, mode or owner: {path}")
    expected = desktop_profile.daemon_account(desktop, "debian", distro)
    daemon = passwd[expected["user"]]
    metadata = stat_info(expected["home"])
    manager_label = "SDDM" if desktop == "kde" else "GDM"
    require(link_target(expected["home"]) is None and
            metadata == (0o750, int(daemon[2]), int(daemon[3])), f"{manager_label} home mode/owner mismatch")
    documents = desktop_documents(account, desktop, distro)
    if desktop == "gnome":
        documents[SCHEMA_ROOT + "/gschemas.compiled"] = compile_gnome_schemas(read, stat_info, children)
    for path, expected in documents.items():
        personal = path.startswith(home + "/")
        actual = read(path)
        if personal:
            require(link_target(path) is None and actual is not None,
                    f"Desktop user settings must be regular files: {path}")
        else:
            require(link_target(path) is None and children(path) is None and actual == (expected.encode() if isinstance(expected, str) else expected),
                    f"Desktop settings differ or are not regular files: {path}")
        owner = (uid, gid) if personal else (0, 0)
        metadata = stat_info(path)
        modes = (0o700, 0o755) if path.endswith(".sh") else (0o600, 0o644)
        if not personal:
            modes = (0o755,) if path == SENSOR_HELPER or path.endswith(".sh") else (0o644,)
        require(metadata is not None and metadata[0] in modes and metadata[1:] == owner,
                f"Desktop settings mode/owner mismatch: {path}")
    for path, target in desktop_links(desktop).items():
        require(link_target(path) == target, f"Desktop unit is not enabled: {path}")
        require(target == "/dev/null" or stat_info(target) is not None, f"Enabled desktop unit target is absent: {target}")
    if desktop == "gnome":
        gnome_user_settings.audit(read, stat_info, link_target, children, account)
    require(stat_info("/etc/systemd/system/psyche-dpkg-configure.service") is None and
            link_target("/etc/systemd/system/multi-user.target.wants/psyche-dpkg-configure.service") is None,
            "A configured desktop image must not defer package configuration to first boot")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog="Use an exclusively owned offline staging tree; no live home or dconf writer may access it.")
    parser.add_argument("rootfs", help="exclusively owned offline staging directory")
    parser.add_argument("--desktop", choices=("console", "kde", "gnome"), default="kde")
    parser.add_argument("--distro", choices=("debian", "ubuntu"), default="debian")
    parser.add_argument("--check", action="store_true", help="validate installed settings without writing")
    arguments = parser.parse_args(argv)
    try:
        if arguments.check:
            require(arguments.desktop != "console", "--check requires a graphical profile")
            tree = RootTree(arguments.rootfs)
            audit_desktop(tree.read, tree.stat, tree.link, desktop_account(),
                          os.environ.get("PSYCHE_ROOT_PASSWORD_HASH", ""), tree.children,
                          arguments.desktop, arguments.distro)
        else:
            install(arguments.rootfs, arguments.desktop, distro=arguments.distro)
    except (OSError, ValueError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    print(f"[PASS] {arguments.distro} {arguments.desktop} settings and accounts")
    return 0


if __name__ == "__main__":
    sys.exit(main())
