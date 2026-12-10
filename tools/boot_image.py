#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Write a boot image with the v2 header layout.

Only the subset this project packs is implemented: one ARM64 kernel, one
ramdisk, one DTB and the split cmdline/extra_cmdline fields. The field order,
the sha1 image id and the page padding follow ``system/tools/mkbootimg`` so the
result is byte-identical to what ``mkbootimg --header_version 2`` writes for the
same inputs.

The upstream tool is not used directly because the packaged ``mkbootimg`` of
some distributions imports a ``gki`` module it does not ship, which makes it
unusable there. Reading images back still goes through ``unpack_bootimg``, so
the format is checked against the upstream reader rather than this writer.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys
from pathlib import Path

MAGIC = b"ANDROID!"
NAME_SIZE = 16
ARGS_SIZE = 512
EXTRA_ARGS_SIZE = 1024
HEADER_V2_SIZE = 1660
# magic, ten u32 fields, name, cmdline, id, extra cmdline, then the v1/v2 tail.
HEADER = struct.Struct(f"<8s10I{NAME_SIZE}s{ARGS_SIZE}s32s{EXTRA_ARGS_SIZE}sIQIIQ")
# Fields are written little endian and the id hashes the sizes the same way, so
# the output does not depend on the host byte order.
SIZE = struct.Struct("<I")


def _pages(length: int, page_size: int) -> int:
    return (length + page_size - 1) // page_size


def _pad(blob: bytes, page_size: int) -> bytes:
    return blob + b"\x00" * (-len(blob) % page_size)


def _image_id(kernel: bytes, ramdisk: bytes, dtb: bytes) -> bytes:
    """sha1 over each present section followed by its u32 size."""
    digest = hashlib.sha1()
    for blob in (kernel, ramdisk, b"", b"", dtb):
        if blob:
            digest.update(blob)
            digest.update(SIZE.pack(len(blob)))
        else:
            digest.update(SIZE.pack(0))
    return digest.digest()


def split_cmdline(cmdline: str) -> tuple[bytes, bytes]:
    """Encode the cmdline as the two asciiz fields the v0-v2 headers carry."""
    encoded = cmdline.encode() + b"\x00"
    limit = ARGS_SIZE + EXTRA_ARGS_SIZE - 1
    if len(encoded) > limit:
        raise ValueError(f"cmdline is {len(encoded)} bytes, the header holds {limit}")
    return encoded[:ARGS_SIZE - 1] + b"\x00", encoded[ARGS_SIZE - 1:]


def build(
    kernel: bytes,
    ramdisk: bytes,
    dtb: bytes,
    cmdline: str,
    *,
    page_size: int = 4096,
    base: int = 0,
    kernel_offset: int = 0x00008000,
    ramdisk_offset: int = 0x01000000,
    dtb_offset: int = 0x01F00000,
    tags_offset: int = 0x00000100,
) -> tuple[bytes, bytes]:
    if not kernel:
        raise ValueError("kernel must not be empty")
    if not dtb:
        raise ValueError("DTB must not be empty")
    if page_size not in {2**i for i in range(11, 15)}:
        raise ValueError(f"unsupported page size: {page_size}")

    first, extra = split_cmdline(cmdline)
    # An absent ramdisk is the only section whose load address is zeroed; the
    # second stage and the recovery DTBO are never used here and stay zero.
    ramdisk_addr = base + ramdisk_offset if ramdisk else 0
    image_id = _image_id(kernel, ramdisk, dtb)

    header = HEADER.pack(
        MAGIC,
        len(kernel),
        base + kernel_offset,
        len(ramdisk),
        ramdisk_addr,
        0,                      # second size
        0,                      # second load address
        base + tags_offset,
        page_size,
        2,                      # header version
        0,                      # os version and patch level
        b"",                    # board name
        first,
        image_id,
        extra,
        0,                      # recovery dtbo size
        0,                      # recovery dtbo offset
        HEADER_V2_SIZE,
        len(dtb),
        base + dtb_offset,
    )
    assert len(header) == HEADER_V2_SIZE, len(header)

    image = b"".join((
        _pad(header, page_size),
        _pad(kernel, page_size),
        _pad(ramdisk, page_size),
        _pad(dtb, page_size),
    ))
    assert len(image) % page_size == 0
    return image, image_id


def _number(text: str) -> int:
    return int(text, 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    pack = sub.add_parser("pack", help="write a v2 boot image")
    pack.add_argument("--kernel", required=True, type=Path)
    pack.add_argument("--ramdisk", required=True, type=Path)
    pack.add_argument("--dtb", required=True, type=Path)
    pack.add_argument("--cmdline", required=True)
    pack.add_argument("--output", required=True, type=Path)
    pack.add_argument("--pagesize", type=_number, default=4096)
    pack.add_argument("--base", type=_number, default=0)
    pack.add_argument("--kernel-offset", type=_number, default=0x00008000)
    pack.add_argument("--ramdisk-offset", type=_number, default=0x01000000)
    pack.add_argument("--dtb-offset", type=_number, default=0x01F00000)
    pack.add_argument("--tags-offset", type=_number, default=0x00000100)
    args = parser.parse_args(argv)

    try:
        image, image_id = build(
            args.kernel.read_bytes(),
            args.ramdisk.read_bytes(),
            args.dtb.read_bytes(),
            args.cmdline,
            page_size=args.pagesize,
            base=args.base,
            kernel_offset=args.kernel_offset,
            ramdisk_offset=args.ramdisk_offset,
            dtb_offset=args.dtb_offset,
            tags_offset=args.tags_offset,
        )
    except (OSError, ValueError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1

    staging = args.output.with_name(f".{args.output.name}.staging")
    staging.write_bytes(image)
    os.replace(staging, args.output)
    print(f"[PASS] boot v2 header: {args.output.name} {len(image)} bytes "
          f"({_pages(len(image), args.pagesize)} pages of {args.pagesize}), "
          f"id 0x{image_id.hex()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
