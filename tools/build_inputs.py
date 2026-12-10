#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Record the offline inputs an image was assembled from.

An image is only reproducible when the files it was built from can be named
again. Each family adapter writes this record next to the images, the release
manifest binds it by hash, and the record names the base image, the package
indexes and the package files the resolver selected -- so a later build can be
compared against this one instead of guessing what a rolling distribution
happened to publish that day.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path


SCHEMA = 1
NAME = "build-inputs.json"
ROLES = ("base", "index", "database", "package")


def digest(path, chunk=1 << 20):
    """Hash a file in bounded reads: a base rootfs tarball is hundreds of MiB."""
    state = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            state.update(block)
    return state.hexdigest()


def entry(role, path):
    """Describe one input file by role, name, size and content hash."""
    if role not in ROLES:
        raise ValueError(f"Unknown input role {role!r}, expected one of {ROLES}")
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"Missing input file: {path}")
    return {"role": role, "file": path.name, "bytes": path.stat().st_size,
            "sha256": digest(path)}


def snapshot(family, distro, inputs):
    """Build the record document, sorted so the file is stable byte for byte."""
    if not inputs:
        raise ValueError("A build record needs at least one input")
    # Two caches can hold the same index file: the same name and content is one
    # input, but the same name with different content would make the record
    # ambiguous, so that is an error instead of a silent overwrite.
    seen = {}
    documents = []
    for item in inputs:
        key = (item["role"], item["file"])
        if key in seen:
            if seen[key] != item["sha256"]:
                raise ValueError(f"Input listed twice with different content: "
                                 f"{item['role']} {item['file']}")
            continue
        seen[key] = item["sha256"]
        documents.append(item)
    return {"schema": SCHEMA, "family": family, "distro": distro,
            "inputs": sorted(documents, key=lambda item: (item["role"], item["file"]))}


def write(output, family, distro, inputs):
    """Write the record into the assembly directory and return its path."""
    document = snapshot(family, distro, inputs)
    target = Path(output) / NAME
    target.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    return target


def parse_inputs(values):
    """Turn ``role=path`` command-line values into records."""
    records = []
    for value in values or []:
        role, separator, path = value.partition("=")
        if not separator or not role or not path:
            raise ValueError(f"Input must be written as ROLE=PATH, not {value!r}")
        records.append(entry(role, path))
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True,
                        help="assembly directory that receives the record")
    parser.add_argument("--family", required=True)
    parser.add_argument("--distro", required=True)
    parser.add_argument("--input", action="append", default=[],
                        metavar="ROLE=PATH", help="base, index, database or package")
    arguments = parser.parse_args(argv)
    try:
        target = write(arguments.output, arguments.family, arguments.distro,
                       parse_inputs(arguments.input))
    except (OSError, ValueError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1
    print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
