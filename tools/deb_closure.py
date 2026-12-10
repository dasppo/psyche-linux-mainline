#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Resolve an offline .deb install set against a base rootfs.

Cross-architecture assembly cannot run apt: it wants a configured dpkg, a
signed Release file and a network. What it does have is a flat pool of .debs
and the ``Packages`` index that describes them. This module turns the requested
package names into the concrete files to unpack, using the base rootfs's dpkg
database as the already-satisfied set, so the answer depends only on the inputs
and never on the host's package state.

Dependency semantics kept deliberately small: ``Depends`` and ``Pre-Depends``
are followed, ``Recommends``/``Suggests`` are not, version constraints are
recorded but not compared (a pool holds one version per name in practice), and
alternatives pick the first candidate that is installed, then the first that
exists in the pool.
"""
import argparse
import gzip
import json
import lzma
import re
import sys
from pathlib import Path


FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*):\s*(.*)$")
# `foo (>= 1.2)`, `foo:any`, `foo [arm64]`, `foo <!nocheck>` -- the pool decides
# versions, so only the name survives.
ATOM_RE = re.compile(r"^\s*([a-z0-9][a-z0-9+.-]*)(?::[a-z0-9-]+)?\s*(?:\([^)]*\))?\s*(?:\[[^]]*\])?\s*(?:<[^>]*>)?\s*$")


class ResolutionError(Exception):
    """A dependency cannot be satisfied from the pool."""


def _open_text(path):
    """Open a Packages index, compressed or not, without trusting its suffix."""
    path = Path(path)
    raw = path.read_bytes()
    if raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw).decode("utf-8", "replace")
    if raw[:6] == b"\xfd7zXZ\x00":
        return lzma.decompress(raw).decode("utf-8", "replace")
    return raw.decode("utf-8", "replace")


def parse_index(text):
    """Return {name: [record, ...]} from a Packages index."""
    packages = {}
    record = {}
    for line in text.splitlines() + [""]:
        if not line.strip():
            if record.get("Package"):
                packages.setdefault(record["Package"], []).append(record)
            record = {}
            continue
        if line[0] in " \t":
            continue
        match = FIELD_RE.match(line)
        if match:
            record[match.group(1)] = match.group(2)
    return packages


def parse_relations(value):
    """Return a list of alternative groups, each a list of package names."""
    groups = []
    if not value:
        return groups
    for clause in value.split(","):
        alternatives = []
        for atom in clause.split("|"):
            match = ATOM_RE.match(atom)
            if match:
                alternatives.append(match.group(1))
        if alternatives:
            groups.append(alternatives)
    return groups


def installed_packages(status_path):
    """Return {name: version} for packages the base rootfs already provides."""
    status_path = Path(status_path)
    if not status_path.is_file():
        raise ResolutionError(f"{status_path} does not exist; the base rootfs is not a dpkg tree")
    installed = {}
    record = {}
    for line in status_path.read_text(errors="replace").splitlines() + [""]:
        if not line.strip():
            if record.get("Package") and record.get("Status", "").split()[-1:] in (
                    ["installed"], ["unpacked"], ["half-configured"]):
                installed[record["Package"]] = record.get("Version", "")
            record = {}
            continue
        match = FIELD_RE.match(line)
        if match:
            record[match.group(1)] = match.group(2)
    return installed


def _candidates(packages, name, arch):
    """Return the records of one name that can be unpacked on this target."""
    usable = []
    for record in packages.get(name, []):
        candidate_arch = record.get("Architecture", "")
        if candidate_arch not in (arch, "all"):
            continue
        usable.append(record)
    return usable


def resolve(packages, installed, requested, arch, pool, allow_missing_pool=False):
    """Return (files, plan) for the requested names.

    ``files`` is a sorted list of pool paths, ``plan`` maps each selected name to
    the dependency that pulled it in so the assembler can print why a package is
    in the image.
    """
    pool = Path(pool)
    selected = {}
    reason = {}
    queue = [(name, "requested") for name in requested]
    while queue:
        name, why = queue.pop(0)
        if name in selected:
            continue
        if name in installed:
            continue
        candidates = _candidates(packages, name, arch)
        if not candidates:
            raise ResolutionError(f"{name} is neither installed in the base rootfs "
                                  f"nor present in the pool index (needed by {why})")
        record = candidates[0]
        filename = record.get("Filename", "")
        if not filename:
            raise ResolutionError(f"{name}: the index entry has no Filename field")
        deb = pool / Path(filename).name
        if not deb.is_file() and not allow_missing_pool:
            raise ResolutionError(f"{name}: {deb} is not in the pool")
        selected[name] = deb
        reason[name] = why
        for field in ("Pre-Depends", "Depends"):
            for alternatives in parse_relations(record.get(field, "")):
                choice = next((alt for alt in alternatives if alt in installed), None)
                if choice is None:
                    choice = next((alt for alt in alternatives
                                   if _candidates(packages, alt, arch)), None)
                if choice is None:
                    raise ResolutionError(
                        f"{name} ({field}) needs one of {', '.join(alternatives)}, "
                        f"none of which is installed or in the pool")
                queue.append((choice, name))
    files = sorted(str(deb) for deb in selected.values())
    plan = {name: {"deb": selected[name].name, "reason": reason[name],
                   "filename": packages[name][0].get("Filename", "")}
            for name in sorted(selected)}
    return files, plan


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--index", required=True, help="Packages or Packages.gz")
    parser.add_argument("--pool", required=True, help="directory holding the .deb files")
    parser.add_argument("--status", required=True, help="base rootfs var/lib/dpkg/status")
    parser.add_argument("--arch", default="arm64")
    parser.add_argument("--request", action="append", default=[],
                        help="package name to install; repeatable")
    parser.add_argument("--plan", help="write the resolution plan as JSON here")
    parser.add_argument("--allow-missing-pool", action="store_true",
                        help="resolve names only; the pool may still be empty")
    arguments = parser.parse_args(argv)
    try:
        packages = parse_index(_open_text(arguments.index))
        installed = installed_packages(arguments.status)
        files, plan = resolve(packages, installed, arguments.request,
                              arguments.arch, arguments.pool,
                              arguments.allow_missing_pool)
    except (ResolutionError, OSError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    if arguments.plan:
        Path(arguments.plan).write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n")
    for path in files:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
