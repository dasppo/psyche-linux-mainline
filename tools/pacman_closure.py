#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Resolve an offline pacman install set against a base rootfs.

Cross-architecture assembly cannot run pacman: it wants a configured local
database, a mirror and a signature check. What it does have is a set of sync
databases and a flat directory of ``.pkg.tar.zst`` files. This module turns the
requested package names into the concrete files to unpack, using the base
rootfs's own local database as the already-satisfied set, so the answer depends
only on the inputs and never on the host's package state.

Dependency semantics kept deliberately small: ``%DEPENDS%`` is followed,
``%OPTDEPENDS%``/``%MAKEDEPENDS%``/``%CHECKDEPENDS%`` are not, version
constraints are recorded but not compared (a mirror holds one version per name
in practice), and a dependency may be satisfied by a package name or by one of
its ``%PROVIDES%`` entries.
"""
import argparse
import json
import re
import sys
import tarfile
from pathlib import Path


SECTION_RE = re.compile(r"^%([A-Z0-9]+)%$")
# `glibc`, `foo>=1.2`, `libfoo.so=1-64`, `bash: for scripting`
SPEC_RE = re.compile(r"^\s*([^<>=:\s]+)")


class ResolutionError(Exception):
    """A dependency cannot be satisfied from the databases."""


def parse_sections(text):
    """Split a pacman ``desc``/``depends`` file into {SECTION: [values]}."""
    sections = {}
    key = None
    for line in text.splitlines():
        if not line.strip():
            key = None
            continue
        match = SECTION_RE.match(line.strip())
        if match:
            key = match.group(1)
            sections.setdefault(key, [])
            continue
        if key is not None:
            sections[key].append(line.strip())
    return sections


def _entry_text(archive, member):
    handle = archive.extractfile(member)
    if handle is None:
        return ""
    return handle.read().decode("utf-8", "replace")


def _iter_entries(path):
    """Yield (entry name, {file: text}) for a .db tarball or a local db dir."""
    path = Path(path)
    if path.is_dir():
        for entry in sorted(path.iterdir()):
            if not entry.is_dir():
                continue
            files = {}
            for name in ("desc", "depends"):
                candidate = entry / name
                if candidate.is_file():
                    files[name] = candidate.read_text(encoding="utf-8", errors="replace")
            if "desc" in files:
                yield entry.name, files
        return
    with tarfile.open(path, "r:*") as archive:
        grouped = {}
        for member in archive.getmembers():
            if not member.isfile() or "/" not in member.name:
                continue
            entry, _, name = member.name.rpartition("/")
            if name not in ("desc", "depends"):
                continue
            grouped.setdefault(entry, {})[name] = _entry_text(archive, member)
        for entry in sorted(grouped):
            if "desc" in grouped[entry]:
                yield entry, grouped[entry]


def _first(sections, key, default=""):
    values = sections.get(key) or []
    return values[0] if values else default


def _record(entry, files, repo):
    desc = parse_sections(files.get("desc", ""))
    depends = parse_sections(files.get("depends", ""))
    name = _first(desc, "NAME")
    if not name:
        return None
    try:
        csize = int(_first(desc, "CSIZE", "0"))
    except ValueError:
        csize = 0
    return {
        "name": name,
        "version": _first(desc, "VERSION"),
        "base": _first(desc, "BASE", name),
        "desc": _first(desc, "DESC"),
        "arch": _first(desc, "ARCH"),
        "filename": _first(desc, "FILENAME"),
        "csize": csize,
        "sha256": _first(desc, "SHA256SUM"),
        "repo": repo,
        "entry": entry,
        "depends": [line for line in depends.get("DEPENDS", []) if line],
        "provides": [line for line in desc.get("PROVIDES", []) if line],
        "conflicts": [line for line in desc.get("CONFLICTS", []) if line],
    }


def load_databases(paths):
    """Return (packages, provides) from sync databases, core first."""
    packages = {}
    provides = {}
    for path in paths:
        repo = Path(path).stem.split(".")[0]
        for entry, files in _iter_entries(path):
            record = _record(entry, files, repo)
            if record is None:
                continue
            packages.setdefault(record["name"], []).append(record)
    for name, records in packages.items():
        provides.setdefault(name, []).extend(records)
        for record in records:
            for spec in record["provides"]:
                provided = spec_name(spec)
                if provided and provided != name:
                    provides.setdefault(provided, []).append(record)
    return packages, provides


def load_local(path):
    """Return the set of names and provided names in a rootfs local database."""
    known = set()
    local = Path(path)
    if local.is_file():
        local = local.parent
    if not local.is_dir():
        return known
    for entry, files in _iter_entries(local):
        record = _record(entry, files, "local")
        if record is None:
            continue
        known.add(record["name"])
        for spec in record["provides"]:
            provided = spec_name(spec)
            if provided:
                known.add(provided)
    return known


def spec_name(spec):
    """`libacl.so=1-64` -> `libacl.so`, `foo>=1.2` -> `foo`, else the name."""
    match = SPEC_RE.match(spec or "")
    return match.group(1) if match else ""


def _prefer(records):
    """Pick a provider deterministically: core before extra, then by name."""
    return sorted(records, key=lambda record: (record["repo"] != "core", record["name"]))


def resolve(packages, provides, installed, requests, pool, allow_missing_pool=False):
    """Return (files, plan) for the requested package names."""
    pool = Path(pool)
    plan = {}
    queue = list(requests)
    missing = []
    while queue:
        request = queue.pop(0)
        name = spec_name(request)
        if not name:
            continue
        if name in installed or name in plan:
            continue
        records = packages.get(name) or provides.get(name) or []
        if not records:
            missing.append(name)
            continue
        record = _prefer(records)[0]
        plan[record["name"]] = record
        queue.extend(record["depends"])
    if missing:
        raise ResolutionError(
            "not in the databases: " + ", ".join(sorted(set(missing))))
    files = []
    absent = []
    for name, record in plan.items():
        target = pool / record["filename"]
        if target.is_file() and target.stat().st_size > 0:
            files.append(target)
        else:
            absent.append(f"{name} ({record['filename']})")
    if absent and not allow_missing_pool:
        raise ResolutionError("not in the pool: " + ", ".join(sorted(absent)))
    return files, plan


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", action="append", default=[], required=True,
                        help="sync database (core.db, extra.db); repeatable")
    parser.add_argument("--pool", required=True, help="directory holding the packages")
    parser.add_argument("--local", help="base rootfs var/lib/pacman/local directory")
    parser.add_argument("--request", action="append", default=[],
                        help="package name to install; repeatable")
    parser.add_argument("--plan", help="write the resolution plan as JSON here")
    parser.add_argument("--allow-missing-pool", action="store_true",
                        help="resolve names only; the pool may still be empty")
    arguments = parser.parse_args(argv)
    try:
        packages, provides = load_databases(arguments.db)
        installed = load_local(arguments.local) if arguments.local else set()
        files, plan = resolve(packages, provides, installed, arguments.request,
                              arguments.pool, arguments.allow_missing_pool)
    except (ResolutionError, OSError, tarfile.TarError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    if arguments.plan:
        Path(arguments.plan).write_text(
            json.dumps(plan, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for path in files:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
