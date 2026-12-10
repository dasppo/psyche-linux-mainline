#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Squash Qualcomm split PIL firmware (.mdt + .bXX) into a single ELF/MBN image."""
import argparse
import struct
from pathlib import Path


def squash_pil(mdt_path: Path, out_path: Path) -> None:
    mdt = mdt_path.read_bytes()
    if len(mdt) < 52 or mdt[:4] != b"\x7fELF":
        raise ValueError(f"{mdt_path} is not a valid ELF/MDT file")

    ei_class = mdt[4]
    if ei_class == 1:
        _, _, _, _, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack_from("<HHIIIIIHHH", mdt, 16)
    elif ei_class == 2:
        _, _, _, _, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack_from("<HHIQQQIHHH", mdt, 16)
    else:
        raise ValueError(f"Unsupported ELF class {ei_class} in {mdt_path}")

    prefix = mdt_path.with_suffix("")
    segments = []

    for idx in range(e_phnum):
        off = e_phoff + idx * e_phentsize
        if ei_class == 1:
            _, p_offset, _, _, p_filesz, _, _, _ = struct.unpack_from("<IIIIIIII", mdt, off)
        else:
            _, _, p_offset, _, _, p_filesz, _, _ = struct.unpack_from("<IIQQQQQQ", mdt, off)
        if p_filesz == 0:
            continue
        seg_file = Path(f"{prefix}.b{idx:02d}")
        if not seg_file.is_file():
            raise FileNotFoundError(f"Missing segment {seg_file} (expected {p_filesz} bytes)")
        seg_data = seg_file.read_bytes()
        if len(seg_data) != p_filesz:
            raise ValueError(f"{seg_file}: size {len(seg_data)} != ELF p_filesz {p_filesz}")
        segments.append((p_offset, seg_data))

    # The .mdt carries the ELF header and the program headers, so they have to
    # be the head of the squashed image; zero-filling that range produced an
    # image no loader could parse even though the tool reported success.
    #
    # Only the part of the .mdt that no segment claims belongs at the head. A
    # split image repeats that header block in its first segment (slpi.b00 and
    # adsp.b00 are byte-identical to the start of their .mdt), and the hash
    # table that follows the program headers sits past the first segment's
    # offset, so copying the whole .mdt would overwrite segment data.
    segments.sort()
    head = min(len(mdt), segments[0][0]) if segments else len(mdt)
    total_size = max([head] + [p_offset + len(data) for p_offset, data in segments])

    out_buf = bytearray(total_size)
    out_buf[:head] = mdt[:head]
    end = head
    for p_offset, seg_data in segments:
        stop = p_offset + len(seg_data)
        if p_offset < end:
            shared = min(stop, end) - p_offset
            if bytes(out_buf[p_offset:p_offset + shared]) != seg_data[:shared]:
                raise ValueError(
                    f"{out_path}: segment at {p_offset:#x} overlaps data ending at {end:#x}"
                )
            if stop <= end:
                continue
            out_buf[end:stop] = seg_data[shared:]
        else:
            out_buf[p_offset:stop] = seg_data
        end = stop

    # Whoever supplied the head, the loader parses the .mdt header and program
    # headers first, so the image must still carry them verbatim.
    header_end = min(len(mdt), e_phoff + e_phentsize * e_phnum)
    if bytes(out_buf[:header_end]) != mdt[:header_end]:
        raise ValueError(
            f"{out_path}: squashed image does not keep the .mdt header and program headers"
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(out_buf)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mdt", type=Path, help="Input .mdt metadata header")
    parser.add_argument("out", type=Path, help="Output squashed .mbn path")
    args = parser.parse_args()
    squash_pil(args.mdt, args.out)
    print(f"[OK] Squashed {args.mdt.name} -> {args.out} ({args.out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
