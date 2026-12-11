#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Select persistent IPv4 legacy iptables in an offline dpkg rootfs.

The alternatives database and its generic/selected links are updated directly
using target-root path semantics. No target binaries, package maintainer scripts,
or host update-alternatives process are executed.
"""
import argparse
import os
import re
import stat
import sys
import tempfile
from pathlib import PurePosixPath

from install_dpkg_desktop import RootTree, rootfs_path
from verify_kernel_bundle import require


MASTER = "/usr/sbin/iptables"
LEGACY = "/usr/sbin/iptables-legacy"
LEGACY_MULTI = "/usr/sbin/xtables-legacy-multi"
SLAVES = {
    "iptables-save": ("/usr/sbin/iptables-save", "/usr/sbin/iptables-legacy-save"),
    "iptables-restore": ("/usr/sbin/iptables-restore", "/usr/sbin/iptables-legacy-restore"),
}
STATE = "/var/lib/dpkg/alternatives/iptables"
ALT_DIR = "/etc/alternatives"
ALT_DB_DIR = "/var/lib/dpkg/alternatives"


def alternatives_state(data, group_name="iptables"):
    """Parse dpkg's alternatives database, retaining slave/choice order."""
    if data is None:
        return None
    require(data.endswith(b"\n\n") and b"\r" not in data and b"\x00" not in data,
            "Malformed IPv4 iptables alternatives database line endings")
    lines = data.decode("utf-8", "strict").split("\n")
    require(len(lines) >= 3 and lines[0] in ("auto", "manual"),
            "Malformed IPv4 iptables alternatives database")
    position = 2
    slaves, choices, priorities = {}, {}, {}
    while position < len(lines) and lines[position]:
        name = lines[position]
        require(position + 1 < len(lines) and
                re.fullmatch(r"[A-Za-z0-9_.+-]+", name) is not None and
                name not in (".", "..", group_name) and name not in slaves,
                "Malformed IPv4 iptables alternatives slave")
        link = lines[position + 1]
        require(link.startswith("/") and link != lines[1] and link not in slaves.values(),
                "Malformed IPv4 iptables alternatives slave link")
        slaves[name] = link
        position += 2
    require(position < len(lines), "Incomplete IPv4 iptables alternatives database")
    position += 1
    while position < len(lines) and lines[position]:
        path = lines[position]
        width = 2 + len(slaves)
        require(position + width <= len(lines) and path not in choices and
                path.startswith("/") and
                re.fullmatch(r"-?[0-9]+", lines[position + 1]) is not None,
                "Malformed IPv4 iptables alternatives choice")
        priority = lines[position + 1]
        priority_digits = priority[1:] if priority.startswith("-") else priority
        normalized_digits = priority_digits.lstrip("0") or "0"
        values = lines[position + 2:position + width]
        require(len(values) == len(slaves) and
                all(not target or target.startswith("/") for target in values),
                "IPv4 iptables alternatives paths must be absolute")
        require(len(normalized_digits) <= 10 and
                int(normalized_digits) <= (2 ** 31 if priority.startswith("-") else 2 ** 31 - 1),
                "IPv4 iptables alternatives priority is outside dpkg's int32 range")
        choices[path] = dict(zip(slaves, values))
        priorities[path] = priority
        position += width
    require(lines[position:] == ["", ""],
            "Malformed IPv4 iptables alternatives terminating blank line")
    require(lines[1].startswith("/") and
            all(path.startswith("/") for path in slaves.values()),
            "IPv4 iptables alternatives paths must be absolute")
    return {"mode": lines[0], "link": lines[1], "slaves": slaves,
            "choices": choices, "priorities": priorities}


def serialize_state(state):
    """Serialize a parsed database without changing registration order/data."""
    lines = [state["mode"], state["link"]]
    for name, link in state["slaves"].items():
        lines.extend((name, link))
    lines.append("")
    for path, choice in state["choices"].items():
        lines.extend((path, state["priorities"][path]))
        lines.extend(choice[name] for name in state["slaves"])
    lines.append("")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _alternatives_header(data, group):
    """Read one complete alternatives database without resolving targets."""
    parsed = alternatives_state(data, group)
    require(parsed is not None,
            f"Missing alternatives database: {group}")
    names = {group, *parsed["slaves"]}
    links = {parsed["link"], *parsed["slaves"].values()}
    return {"group": group, "names": names, "links": links}


def _alternatives_paths(group):
    paths = group["links"] | {f"{ALT_DIR}/{name}" for name in group["names"]}
    return paths | {f"{ALT_DB_DIR}/{group['group']}"}


def _alternatives_leaves(tree, group):
    """Resolve owned parents only, retaining each generic/selected link leaf."""
    return {os.path.normpath(str(_raw_leaf(tree, path)))
            for path in _alternatives_paths(group)}


def _paths_overlap(left, right):
    return any(a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)
               for a in left for b in right)


def _check_cross_group_conflicts(tree, state):
    """Reject alternatives-name or generic-link ownership overlaps read-only."""
    if tree.stat(ALT_DB_DIR) is None:
        return set()
    entries = tree.children(ALT_DB_DIR)
    require(entries is not None,
            "Alternatives database directory is not a directory")
    require(all(re.fullmatch(r"[A-Za-z0-9_.+-]+", name) for name in entries),
            "Malformed alternatives database filename")

    planned = [_alternatives_header(serialize_state(state), "iptables")]
    if "ip6tables" in entries:
        path = f"{ALT_DB_DIR}/ip6tables"
        require(tree.link(path) is None and tree.children(path) is None,
                "IPv6 alternatives database must be a single-link regular file")
        planned.append(_alternatives_header(tree.read(path), "ip6tables"))

    planned_leaves = [_alternatives_leaves(tree, group) for group in planned]
    for index, left in enumerate(planned_leaves):
        for right in planned_leaves[index + 1:]:
            require(not _paths_overlap(left, right),
                    "Conflicting IPv4/IPv6 alternatives ownership")

    inspected_paths = set()
    for group in planned[1:]:
        inspected_paths.update(_alternatives_paths(group))
    planned_groups = {entry["group"] for entry in planned}
    for group in entries:
        if group in planned_groups:
            continue
        path = f"{ALT_DB_DIR}/{group}"
        require(tree.link(path) is None and tree.children(path) is None,
                f"Alternatives database must be a single-link regular file: {group}")
        other = _alternatives_header(tree.read(path), group)
        other_leaves = _alternatives_leaves(tree, other)
        require(not any(_paths_overlap(current, other_leaves)
                        for current in planned_leaves),
                f"Conflicting alternatives group ownership: {group}")
        inspected_paths.update(_alternatives_paths(other))
    return inspected_paths


def legacy_registered(state):
    return (state is not None and state["link"] == MASTER and
            all(state["slaves"].get(name) == link and
                state["choices"].get(LEGACY, {}).get(name) == target
                for name, (link, target) in SLAVES.items()))


def executable(tree, is_file, path):
    resolved = rootfs_path(path, tree.link)
    metadata = tree.stat(resolved)
    require(metadata is not None and is_file(resolved) and metadata[0] & 0o111,
            f"Containers require an executable regular file: {path}")
    return resolved


def check_payload(tree, is_file):
    executable(tree, is_file, "/usr/bin/docker")
    resolved = [rootfs_path(path, tree.link)
                for path in (LEGACY, *(target for link, target in SLAVES.values()))]
    require(all(path == LEGACY_MULTI for path in resolved),
            "IPv4 iptables legacy, save and restore must resolve literally to "
            "/usr/sbin/xtables-legacy-multi")
    require(executable(tree, is_file, LEGACY_MULTI) == LEGACY_MULTI,
            "IPv4 legacy multi backend must be an executable regular file at "
            "/usr/sbin/xtables-legacy-multi")
    return LEGACY_MULTI


def selected_links(state):
    """Return links to install and generic/alternative paths to remove."""
    generic = [(MASTER, f"{ALT_DIR}/iptables")]
    selected = [(f"{ALT_DIR}/iptables", LEGACY)]
    absent = []
    choice = state["choices"][LEGACY]
    for name, link in state["slaves"].items():
        target = choice[name]
        path = f"{ALT_DIR}/{name}"
        if target:
            generic.append((link, path))
            selected.append((path, target))
        else:
            absent.extend((link, path))
    return generic, selected, absent


def audit_containers(tree, is_file, is_single_link_file=None):
    """Check CLI/backend payloads and all links represented by the DB."""
    check_payload(tree, is_file)
    require(tree.link(STATE) is None,
            "IPv4 iptables alternatives database must not be a symlink")
    if is_single_link_file is not None:
        require(is_single_link_file(STATE),
                "IPv4 iptables alternatives database must be a single-link regular file")
    state = alternatives_state(tree.read(STATE))
    require(legacy_registered(state) and state["mode"] == "manual",
            "IPv4 iptables alternatives must persistently select legacy in manual mode")
    generic, selected, empty = selected_links(state)
    require(all(tree.link(path) == target for path, target in generic),
            "IPv4 iptables generic links do not match the alternatives database")
    require(all(tree.link(path) == target for path, target in selected) and
            all(tree.link(path) is None and tree.stat(path) is None for path in empty),
            "IPv4 iptables links do not match the selected legacy choice")
    require(all(tree.stat(target) is not None for _path, target in selected),
            "IPv4 iptables selected alternatives contain a missing target")


def _raw_leaf(tree, path):
    logical = PurePosixPath(path)
    return tree.path(str(logical.parent)) / logical.name


def _preflight_parent(tree, path, missing):
    logical = PurePosixPath(path)
    prefixes = []
    for part in logical.parent.parts:
        if part == "/":
            continue
        prefixes.append(part)
        prefix = "/" + "/".join(prefixes)
        physical = tree.path(prefix)
        if physical.exists():
            require(physical.is_dir(), f"Rootfs parent is not a directory: {prefix}")
        else:
            missing.add(prefix)


def _preflight_leaf(tree, path, missing, database=False):
    _preflight_parent(tree, path, missing)
    leaf = _raw_leaf(tree, path)
    try:
        metadata = leaf.lstat()
    except FileNotFoundError:
        return leaf, None
    if database:
        require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1,
                "IPv4 iptables alternatives database must be a single-link regular file")
    else:
        require(stat.S_ISLNK(metadata.st_mode),
                f"Refusing to replace a non-symlink rootfs path: {path}")
    return leaf, metadata


def _write_state(tree, leaf, data, metadata):
    """Atomically replace the alternatives DB through one same-directory temp."""
    mode = stat.S_IMODE(metadata.st_mode) if metadata is not None else 0o644
    uid, gid = (metadata.st_uid, metadata.st_gid) if metadata is not None else (0, 0)
    descriptor, temporary = tempfile.mkstemp(prefix=".iptables.", dir=leaf.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            os.fchown(output.fileno(), uid, gid)
            os.fchmod(output.fileno(), mode)
        os.replace(temporary, leaf)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def _single_link_file(tree, path):
    leaf = _raw_leaf(tree, path)
    try:
        metadata = leaf.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1


def install(rootfs):
    tree = RootTree(rootfs)
    is_file = lambda path: tree.path(path).is_file()
    check_payload(tree, is_file)

    missing_directories = set()
    state_leaf, state_metadata = _preflight_leaf(
        tree, STATE, missing_directories, database=True)
    raw_state = state_leaf.read_bytes() if state_metadata is not None else None
    state = alternatives_state(raw_state)
    if state is None:
        state = {"mode": "manual", "link": MASTER,
                 "slaves": {name: link for name, (link, target) in SLAVES.items()},
                 "choices": {LEGACY: {name: target for name, (link, target) in SLAVES.items()}},
                 "priorities": {LEGACY: "10"}}
    else:
        require(state["link"] == MASTER,
                "Existing IPv4 iptables alternatives group has an unexpected master link")
        require(legacy_registered(state),
                "Existing IPv4 iptables alternatives group lacks a complete legacy registration")
        state["mode"] = "manual"

    other_paths = _check_cross_group_conflicts(tree, state)
    generic, selected, empty = selected_links(state)
    for _path, target in selected:
        resolved_target = rootfs_path(target, tree.link)
        require(tree.stat(resolved_target) is not None,
                f"Missing selected IPv4 iptables alternative target: {target}")

    write_paths = [path for path, target in generic + selected] + empty
    logical_paths = [os.path.normpath(path) for path in [STATE, *write_paths]]
    for index, left in enumerate(logical_paths):
        for right in logical_paths[index + 1:]:
            require(not _paths_overlap((left,), (right,)),
                    "IPv4 iptables logical write paths overlap a managed parent")
    physical_leaves = {STATE: state_leaf}
    for path in write_paths:
        leaf, _metadata = _preflight_leaf(tree, path, missing_directories)
        physical_leaves[path] = leaf

    # A malformed DB must not make two logical operations mutate one inode/path.
    unique = {}
    for path, leaf in physical_leaves.items():
        canonical = os.path.normpath(str(leaf))
        require(canonical not in unique,
                f"Conflicting IPv4 iptables rootfs paths: {unique.get(canonical)} and {path}")
        unique[canonical] = path
    leaves = tuple(unique)
    for index, left in enumerate(leaves):
        for right in leaves[index + 1:]:
            require(not right.startswith(left + os.sep) and
                    not left.startswith(right + os.sep),
                    "IPv4 iptables rootfs write path overlaps a managed parent")

    def stable_parent_link(candidate):
        canonical = os.path.normpath(str(tree.root / candidate.lstrip("/")))
        require(canonical not in unique,
                "IPv4 iptables parent resolution traverses a managed write path")
        return tree.link(candidate)

    for path in set(physical_leaves) | other_paths:
        rootfs_path(str(PurePosixPath(path).parent), stable_parent_link)

    for directory in sorted(missing_directories, key=lambda item: len(PurePosixPath(item).parts)):
        if not tree.path(directory).exists():
            tree.directory(directory, 0o755, (0, 0))

    for path, target in generic + selected:
        if tree.link(path) != target:
            tree.symlink(path, target)
    for path in empty:
        leaf = _raw_leaf(tree, path)
        if os.path.lexists(leaf):
            leaf.unlink()

    encoded = serialize_state(state)
    if raw_state != encoded:
        _write_state(tree, state_leaf, encoded, state_metadata)
    audit_containers(tree, is_file, lambda path: _single_link_file(tree, path))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("rootfs")
    arguments = parser.parse_args(argv)
    try:
        install(arguments.rootfs)
    except (OSError, ValueError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    print("[PASS] Docker CLI and persistent IPv4 legacy iptables selection")
    return 0


if __name__ == "__main__":
    sys.exit(main())
