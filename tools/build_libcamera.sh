#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Build a minimal patched libcamera 0.7.1 runtime overlay (libcamera,
# libcamera-base, simple SoftISP IPA + signature, qcam, cam, gstreamer plugin)
# from the supplied libcamera 0.7.1 source tree.
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }
# The overlay ships code for the phone, so a staged payload that is not an
# AArch64 object (a stray text file, or a host build) must not reach it.
require_elf() {
    python3 -c 'import sys; d = open(sys.argv[1], "rb").read(20); sys.exit(0 if len(d) == 20 and d[:7] == b"\x7fELF\x02\x01\x01" and d[18:20] == b"\xb7\x00" else 1)' "$1" \
        || fail "Staged runtime file is not an AArch64 ELF: $2"
}
[[ $# == 2 && -n $2 && ${2##*/} != . && ${2##*/} != .. && -n ${2##*/} ]] || {
    echo 'usage: build_libcamera.sh LIBCAMERA_SOURCE_DIRECTORY NEW_OUTPUT_DIRECTORY' >&2
    exit 2
}
source_dir=$(cd -- "$1" && pwd -P)
output_parent=$(cd -- "$(dirname -- "$2")" && pwd -P)
output_dir="$output_parent/$(basename -- "$2")"
[[ ! -e $output_dir && ! -L $output_dir ]] || fail 'Output directory already exists.'
grep -Eq "^[[:space:]]*version[[:space:]]*:[[:space:]]*'0[.]7[.]1'," \
    "$source_dir/meson.build" || fail 'Expected libcamera 0.7.1 sources.'

required_sources=(
    src/ipa/libipa/camera_sensor_helper.cpp
    src/ipa/simple/soft_simple.cpp
    src/ipa/ipa-sign.sh
    src/libcamera/sensor/camera_sensor_properties.cpp
)
for rel in "${required_sources[@]}"; do
    [[ -f "$source_dir/$rel" ]] || fail "Required source is missing: $rel"
done

cxx=${CXX:-c++}
strip_bin=${STRIP:-strip}
for command in "$cxx" "$strip_bin" meson pkg-config python3 openssl; do
    command -v "$command" >/dev/null || fail "Required build tool is missing: $command"
done
compiler_version=$("$cxx" -dumpfullversion -dumpversion)
compiler_target=$("$cxx" -dumpmachine)

mkdir -- "$output_dir"
work="$output_dir/.build"
mkdir -- "$work"
trap 'rm -rf -- "$work"' EXIT

meson setup "$work/meson" "$source_dir" \
    --prefix=/usr \
    --libdir=lib \
    --buildtype=release \
    -Dpipelines=simple,uvcvideo \
    -Dipas=simple \
    -Dv4l2=true \
    -Dqcam=enabled \
    -Dcam=enabled \
    -Dgstreamer=enabled \
    -Dlc-compliance=disabled \
    -Dpycamera=disabled \
    -Ddocumentation=disabled \
    -Dtest=false \
    -Dwerror=false

meson compile -C "$work/meson"
DESTDIR="$work/stage" meson install --no-rebuild -C "$work/meson"

# Strip ELF binaries before signing IPAs so signatures match final bytes on disk.
staged=$(mktemp)
if ! find "$work/stage/usr" -type f -print0 > "$staged"; then
    fail "Cannot list the staged tree: $work/stage/usr"
fi
while IFS= read -r -d '' file; do
    if python3 -c 'import sys; sys.exit(0 if open(sys.argv[1], "rb").read(4) == b"\x7fELF" else 1)' "$file"; then
        "$strip_bin" "$file"
    fi
done < "$staged"
rm -f -- "$staged"

ipa_key=$(find "$work/meson" -type f -name '*ipa-priv-key.pem' | head -n 1)
[[ -n $ipa_key && -s $ipa_key ]] || fail 'Missing IPA signing key in meson build.'
shopt -s nullglob
ipas=("$work/stage/usr/lib/libcamera/ipa"/ipa*.so)
shopt -u nullglob
[[ ${#ipas[@]} -gt 0 ]] || fail 'Missing compiled IPA modules.'
for ipa in "${ipas[@]}"; do
    bash "$source_dir/src/ipa/ipa-sign.sh" "$ipa_key" "$ipa" "$ipa.sign"
    [[ -s "$ipa.sign" ]] || fail "Failed to sign IPA: $ipa"
done

overlay="$work/rootfs-overlay"
mkdir -p -- "$overlay"
runtime_paths=(
    usr/lib/libcamera.so.0.7.1
    usr/lib/libcamera-base.so.0.7.1
    usr/lib/libcamera/ipa/ipa_soft_simple.so
    usr/lib/libcamera/ipa/ipa_soft_simple.so.sign
    usr/bin/qcam
    usr/bin/cam
    usr/lib/gstreamer-1.0/libgstlibcamera.so
    usr/libexec/libcamera/v4l2-compat.so
)
for rel in "${runtime_paths[@]}"; do
    src="$work/stage/$rel"
    [[ -s $src ]] || fail "Missing staged runtime file: $rel"
    [[ $rel == *.sign ]] || require_elf "$src" "$rel"
    install -D -m "$([[ $rel == *.sign ]] && echo 0644 || echo 0755)" "$src" "$overlay/$rel"
done
if [[ -d "$work/stage/usr/libexec/libcamera" ]]; then
    libexec=$(mktemp)
    if ! find "$work/stage/usr/libexec/libcamera" -type f -print0 > "$libexec"; then
        fail "Cannot list the staged libcamera helpers: $work/stage/usr/libexec/libcamera"
    fi
    while IFS= read -r -d '' file; do
        rel=${file#"$work/stage/"}
        [[ -e "$overlay/$rel" ]] || install -D -m 0755 "$file" "$overlay/$rel"
    done < "$libexec"
    rm -f -- "$libexec"
fi

python3 - "$overlay" "$work/build-metadata.json" "$compiler_version" "$compiler_target" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

overlay = Path(sys.argv[1])
out = Path(sys.argv[2])
files = {}
for path in sorted(p for p in overlay.rglob("*") if p.is_file()):
    files[str(path.relative_to(overlay))] = hashlib.sha256(path.read_bytes()).hexdigest()
out.write_text(json.dumps({
    "application": "libcamera",
    "libcamera_version": "0.7.1",
    "compiler_version": sys.argv[3],
    "compiler_target": sys.argv[4],
    "files": files,
}, indent=2, sort_keys=True) + "\n")
PY

mv -- "$overlay" "$work/build-metadata.json" "$output_dir/"
echo 'Built libcamera overlay and build-metadata.json.'
