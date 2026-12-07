#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Add the empty /__symbols__ node that Qualcomm ufdt requires.

This is sufficient when the overlay's /__fixups__ node is empty. Verify that
the base DTB changes only by the addition of this node.

Both the v16 header (no ``size_dt_struct``) and the v17 header are accepted.
The memory reservation map is read as zero-terminated records instead of as the
byte range between two arbitrary block offsets, so a valid blob whose blocks are
ordered unusually still keeps its reservations. The result is always written
with a canonical v17 layout: header, reservation map, structure block, strings.
"""
from __future__ import annotations

import argparse
import os
import shutil
import struct
import subprocess
import tempfile
import sys
from pathlib import Path

FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE = 0x1
FDT_END_NODE = 0x2
FDT_PROP = 0x3
FDT_NOP = 0x4
FDT_END = 0x9

# struct fdt_header, big endian. v16 stops after size_dt_strings; v17 appends
# size_dt_struct. Writing a v17 header for every input keeps one code path.
HEADER_V16 = struct.Struct(">9I")   # 36 bytes: fields up to size_dt_strings
HEADER = struct.Struct(">10I")      # 40 bytes: adds size_dt_struct
RESERVATION = struct.Struct(">QQ")


def _struct_extent(blob: bytes, off_struct: int) -> int:
    """Return the offset just past the structure block's final FDT_END tag.

    Only needed for v16 blobs, which do not record size_dt_struct. Walking the
    tags is the only portable way to size the block without libfdt.
    """
    pos = off_struct
    depth = 0
    while pos + 4 <= len(blob):
        tag, = struct.unpack_from(">I", blob, pos)
        if tag == FDT_BEGIN_NODE:
            end = blob.find(b"\x00", pos + 4)
            if end < 0:
                raise ValueError("unterminated node name")
            depth += 1
            pos = (end + 1 + 3) & ~3
        elif tag == FDT_END_NODE:
            depth -= 1
            if depth < 0:
                raise ValueError("structure block closes the root node twice")
            pos += 4
        elif tag == FDT_PROP:
            if pos + 12 > len(blob):
                raise ValueError("truncated property header")
            length, = struct.unpack_from(">I", blob, pos + 4)
            pos = (pos + 12 + length + 3) & ~3
        elif tag == FDT_NOP:
            pos += 4
        elif tag == FDT_END:
            if depth != 0:
                raise ValueError("structure block ends inside a node")
            return pos + 4
        else:
            raise ValueError(f"bad tag {tag:#x} at {pos}")
    raise ValueError("structure block has no FDT_END tag")


def _reservations(blob: bytes, off_memrsvmap: int) -> tuple[list[tuple[int, int]], int]:
    """Read the zero-terminated reservation records; return entries and end offset."""
    entries: list[tuple[int, int]] = []
    pos = off_memrsvmap
    while True:
        if pos + RESERVATION.size > len(blob):
            raise ValueError("memory reservation map is not terminated")
        address, size = RESERVATION.unpack_from(blob, pos)
        pos += RESERVATION.size
        if address == 0 and size == 0:
            return entries, pos
        entries.append((address, size))


def parse(blob: bytes) -> dict:
    if len(blob) < HEADER.size:
        raise ValueError("blob is shorter than an FDT header")
    (magic, totalsize, off_struct, off_strings, off_memrsvmap,
     version, last_comp, boot_cpuid, size_strings) = HEADER_V16.unpack_from(blob, 0)
    if magic != FDT_MAGIC:
        raise ValueError("not an FDT blob")
    if totalsize != len(blob):
        raise ValueError(f"totalsize {totalsize} != file size {len(blob)}")
    if version < 16:
        raise ValueError(f"unsupported FDT version {version}")
    if last_comp > version:
        raise ValueError(f"last compatible version {last_comp} exceeds {version}")
    if version >= 17:
        size_struct, = struct.unpack_from(">I", blob, 36)
        if off_struct + size_struct > len(blob):
            raise ValueError("structure block exceeds the blob")
    else:
        size_struct = _struct_extent(blob, off_struct) - off_struct
    if off_memrsvmap % 8:
        raise ValueError("misaligned memory reservation map")
    if off_strings + size_strings > len(blob):
        raise ValueError("strings block exceeds the blob")
    if off_struct % 4:
        raise ValueError("misaligned structure block")

    reservations, rsv_end = _reservations(blob, off_memrsvmap)
    blocks = [(off_struct, off_struct + size_struct), (off_strings, off_strings + size_strings)]
    if any(off_memrsvmap < end and start < rsv_end for start, end in blocks):
        raise ValueError("memory reservation map overlaps another block")

    return {
        "totalsize": totalsize,
        "off_struct": off_struct,
        "off_strings": off_strings,
        "off_memrsvmap": off_memrsvmap,
        "version": version,
        "last_comp": last_comp,
        "boot_cpuid": boot_cpuid,
        "reservations": reservations,
        "mem_rsv": blob[off_memrsvmap:rsv_end],
        "struct": blob[off_struct:off_struct + size_struct],
        "strings": blob[off_strings:off_strings + size_strings],
    }


def walk(struct_block: bytes):
    """Yield (depth, kind, payload) in document order, ending at the final FDT_END."""
    pos = 0
    depth = 0
    while pos + 4 <= len(struct_block):
        tag, = struct.unpack_from(">I", struct_block, pos)
        if tag == FDT_BEGIN_NODE:
            end = struct_block.index(b"\x00", pos + 4)
            yield depth, "node", struct_block[pos + 4:end].decode()
            depth += 1
            pos = (end + 1 + 3) & ~3
        elif tag == FDT_END_NODE:
            depth -= 1
            yield depth, "end", ""
            pos += 4
        elif tag == FDT_PROP:
            length, nameoff = struct.unpack_from(">II", struct_block, pos + 4)
            yield depth, "prop", (nameoff, length)
            pos = (pos + 12 + length + 3) & ~3
        elif tag == FDT_NOP:
            pos += 4
        elif tag == FDT_END:
            return
        else:
            raise ValueError(f"bad tag {tag:#x} at {pos}")


def root_children(struct_block: bytes) -> list[str]:
    return [payload for depth, kind, payload in walk(struct_block)
            if kind == "node" and depth == 1]


def root_close_offset(struct_block: bytes) -> int:
    """Byte offset of the root node's closing FDT_END_NODE.

    New children must be inserted *before* this tag, while depth is still 1.
    Returning the offset just past it would create a sibling of the root node,
    which is invalid FDT structure and hides the node from libfdt.
    """
    pos = 0
    depth = 0
    while pos + 4 <= len(struct_block):
        tag, = struct.unpack_from(">I", struct_block, pos)
        if tag == FDT_BEGIN_NODE:
            end = struct_block.index(b"\x00", pos + 4)
            depth += 1
            pos = (end + 1 + 3) & ~3
        elif tag == FDT_END_NODE:
            depth -= 1
            if depth == 0:
                return pos
            pos += 4
        elif tag == FDT_PROP:
            length, = struct.unpack_from(">I", struct_block, pos + 4)
            pos = (pos + 12 + length + 3) & ~3
        elif tag == FDT_NOP:
            pos += 4
        elif tag == FDT_END:
            break
        else:
            raise ValueError(f"bad tag {tag:#x}")
    raise ValueError("root node never closes")


def rebuild(parsed: dict, extra: list[tuple[str, list[tuple[str, bytes]]]]) -> bytes:
    struct_block = parsed["struct"]
    insert_at = root_close_offset(struct_block)

    strings = bytearray(parsed["strings"])

    def string_offset(name: str) -> int:
        key = name.encode() + b"\x00"
        found = bytes(strings).find(key)
        if found >= 0:
            return found
        offset = len(strings)
        strings.extend(key)
        return offset

    added = bytearray()
    for node_name, props in extra:
        added.extend(struct.pack(">I", FDT_BEGIN_NODE))
        raw = node_name.encode() + b"\x00"
        added.extend(raw)
        added.extend(b"\x00" * ((4 - len(added) % 4) % 4))
        for prop_name, value in props:
            added.extend(struct.pack(">III", FDT_PROP, len(value), string_offset(prop_name)))
            added.extend(value)
            added.extend(b"\x00" * ((4 - len(value) % 4) % 4))
        added.extend(struct.pack(">I", FDT_END_NODE))

    new_struct = struct_block[:insert_at] + bytes(added) + struct_block[insert_at:]
    new_struct += b"\x00" * ((4 - len(new_struct) % 4) % 4)

    # Canonical layout: the reservation map goes right after the header and is
    # rewritten from the parsed entries, so its placement in the input no
    # longer matters.
    mem_rsv = b"".join(RESERVATION.pack(address, size)
                       for address, size in parsed["reservations"])
    mem_rsv += b"\x00" * RESERVATION.size
    off_memrsvmap = HEADER.size            # 40, already 8-byte aligned
    off_struct = off_memrsvmap + len(mem_rsv)
    off_strings = off_struct + len(new_struct)
    totalsize = off_strings + len(strings)

    out = bytearray(totalsize)
    HEADER.pack_into(out, 0, FDT_MAGIC, totalsize, off_struct, off_strings, off_memrsvmap,
                     17, 16, parsed["boot_cpuid"], len(strings), len(new_struct))
    out[off_memrsvmap:off_struct] = mem_rsv
    out[off_struct:off_strings] = new_struct
    out[off_strings:] = strings
    return bytes(out)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--in", dest="src", type=Path, required=True)
    parser.add_argument("--out", dest="dst", type=Path, required=True)
    parser.add_argument("--dtc", default="dtc")
    args = parser.parse_args()

    if shutil.which(args.dtc) is None:
        print(f"[FAIL] {args.dtc} not on PATH", file=sys.stderr)
        return 2

    blob = args.src.read_bytes()
    parsed = parse(blob)
    before = root_children(parsed["struct"])

    already_present = "__symbols__" in before
    result = blob if already_present else rebuild(parsed, [("__symbols__", [])])

    after_parsed = parse(result)
    after = root_children(after_parsed["struct"])
    if "__symbols__" not in after:
        print("[FAIL] /__symbols__ missing after rebuild", file=sys.stderr)
        return 1
    if [n for n in after if n != "__symbols__"] != [n for n in before if n != "__symbols__"]:
        print("[FAIL] other root children changed", file=sys.stderr)
        return 1
    if after_parsed["reservations"] != parsed["reservations"]:
        print("[FAIL] memory reservation map changed: "
              f"{parsed['reservations']} -> {after_parsed['reservations']}", file=sys.stderr)
        return 1
    if after_parsed["mem_rsv"] != parsed["mem_rsv"]:
        print("[FAIL] memory reservation records are not byte-identical", file=sys.stderr)
        return 1
    if after_parsed["strings"][:len(parsed["strings"])] != parsed["strings"]:
        print("[FAIL] existing strings were modified", file=sys.stderr)
        return 1

    # Stage next to the destination and only swap it in after dtc accepts the
    # result, so a rejected blob never replaces a usable DTB.
    target = args.dst.resolve(strict=False) if args.dst.is_symlink() else args.dst
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, staging_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    staging = Path(staging_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(result)
        os.chmod(staging, 0o600)

        probe = subprocess.run([args.dtc, "-qqq", "-I", "dtb", "-O", "dts", str(staging)],
                               capture_output=True, text=True)
        if probe.returncode != 0:
            print(f"[FAIL] dtc rejects the result: {probe.stderr.strip()}", file=sys.stderr)
            return 1
        if "__symbols__" not in probe.stdout:
            print("[FAIL] dtc does not report __symbols__", file=sys.stderr)
            return 1
        reported = []
        for line in probe.stdout.splitlines():
            if not line.startswith("/memreserve/"):
                continue
            fields = line.split()
            if len(fields) < 3:
                print(f"[FAIL] unparsable memreserve line: {line}", file=sys.stderr)
                return 1
            try:
                reported.append((int(fields[1], 16), int(fields[2].rstrip(";"), 16)))
            except ValueError:
                print(f"[FAIL] unparsable memreserve line: {line}", file=sys.stderr)
                return 1
        if reported != parsed["reservations"]:
            print("[FAIL] dtc reads back a different reservation map: "
                  f"{parsed['reservations']} -> {reported}", file=sys.stderr)
            return 1
        os.replace(staging, target)
    finally:
        if staging.exists():
            staging.unlink()

    action = "existing /__symbols__ preserved" if already_present else "empty /__symbols__ added"
    print(f"[PASS] {action}: {args.src.name} -> {args.dst.name}")
    print(f"       {len(blob)} -> {len(result)} bytes (+{len(result) - len(blob)}); "
          f"{len(parsed['reservations'])} reservation(s) and existing strings byte-identical.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
