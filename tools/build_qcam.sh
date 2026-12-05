#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Build the supplied libcamera 0.7.1 qcam sources against the installed SDK.
# Apply any desired source patch before invoking this script.
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }
[[ $# == 2 && -n $2 && ${2##*/} != . && ${2##*/} != .. && -n ${2##*/} ]] || {
    echo 'usage: build_qcam.sh LIBCAMERA_SOURCE_DIRECTORY NEW_OUTPUT_DIRECTORY' >&2
    exit 2
}
source_dir=$(cd -- "$1" && pwd -P)
output_parent=$(cd -- "$(dirname -- "$2")" && pwd -P)
output_dir="$output_parent/$(basename -- "$2")"
[[ ! -e $output_dir && ! -L $output_dir ]] || fail 'Output directory already exists.'
grep -Eq "^[[:space:]]*version[[:space:]]*:[[:space:]]*'0[.]7[.]1'," \
    "$source_dir/meson.build" || fail 'Expected libcamera 0.7.1 sources.'

qcam_sources=(cam_select_dialog format_converter main main_window message_handler
              viewfinder_gl viewfinder_qt)
common_sources=(image options ppm_writer stream_options)
moc_headers=(cam_select_dialog main_window viewfinder_gl viewfinder_qt)
resources=(assets/feathericons/feathericons.qrc assets/shader/shaders.qrc)
sources=()
for name in "${qcam_sources[@]}"; do
    sources+=("$source_dir/src/apps/qcam/$name.cpp")
done
for name in "${common_sources[@]}"; do
    sources+=("$source_dir/src/apps/common/$name.cpp")
done
for file in "${sources[@]}"; do
    [[ -f $file ]] || fail 'A required application source is missing.'
done
for name in "${moc_headers[@]}"; do
    [[ -f $source_dir/src/apps/qcam/$name.h ]] || fail 'A required moc header is missing.'
done
for name in "${resources[@]}"; do
    [[ -f $source_dir/src/apps/qcam/$name ]] || fail 'A required resource collection is missing.'
done

cxx=${CXX:-c++}
for command in "$cxx" pkg-config python3; do
    command -v "$command" >/dev/null || fail 'A required build tool is missing.'
done
pkg-config --exact-version=0.7.1 libcamera libcamera-base || \
    fail 'Installed libcamera and libcamera-base must both be 0.7.1.'
qt_modules=(Qt6Core Qt6Gui Qt6OpenGL Qt6OpenGLWidgets Qt6Widgets)
pkg-config --atleast-version=6.2 Qt6Core || fail 'Qt 6.2 or newer is required.'
qt_version=$(pkg-config --modversion Qt6Core)
pkg-config --exact-version="$qt_version" "${qt_modules[@]}" || \
    fail 'The required Qt6 modules must have matching versions.'
qt_libexec=$(pkg-config --variable=libexecdir Qt6Core)
[[ -n $qt_libexec && -x $qt_libexec/moc && -x $qt_libexec/rcc ]] || \
    fail 'Qt6 moc and rcc are required in the Qt6Core libexecdir.'
moc="$qt_libexec/moc"
rcc="$qt_libexec/rcc"
[[ $("$moc" -v 2>&1) == "moc $qt_version" && \
   $("$rcc" -v 2>&1) == "rcc $qt_version" ]] || fail 'Qt6 tool versions do not match the SDK.'

packages=(libcamera libcamera-base "${qt_modules[@]}")
defines=(-DQT_NO_KEYWORDS)
tiff_version=
if pkg-config --exists libtiff-4; then
    [[ -f $source_dir/src/apps/common/dng_writer.cpp ]] || fail 'DNG writer source is missing.'
    sources+=("$source_dir/src/apps/common/dng_writer.cpp")
    packages+=(libtiff-4)
    defines+=(-DHAVE_TIFF)
    tiff_version=$(pkg-config --modversion libtiff-4)
fi
cflags_text=$(pkg-config --cflags "${packages[@]}")
libs_text=$(pkg-config --libs "${packages[@]}")
read -r -a cflags <<< "$cflags_text"
read -r -a libs <<< "$libs_text"
moc_flags=()
for flag in "${cflags[@]}"; do
    case "$flag" in
        -I*|-D*|-U*) moc_flags+=("$flag") ;;
    esac
done
compiler_version=$("$cxx" -dumpfullversion -dumpversion)
compiler_target=$("$cxx" -dumpmachine)

# mkdir atomically refuses an output created by another invocation.
mkdir -- "$output_dir"
work="$output_dir/.build"
mkdir -- "$work"
trap 'rm -rf -- "$work"' EXIT
for name in "${moc_headers[@]}"; do
    generated="$work/moc_$name.cpp"
    "$moc" "${defines[@]}" "${moc_flags[@]}" \
        "$source_dir/src/apps/qcam/$name.h" -o "$generated"
    sources+=("$generated")
done
for resource in "${resources[@]}"; do
    name=$(basename -- "$resource" .qrc)
    generated="$work/qrc_$name.cpp"
    "$rcc" --name "$name" "$source_dir/src/apps/qcam/$resource" -o "$generated"
    sources+=("$generated")
done
"$cxx" -std=c++20 -O2 -fPIC -pthread "${defines[@]}" \
    "-ffile-prefix-map=$source_dir=libcamera" "-ffile-prefix-map=$output_dir=build" \
    "${cflags[@]}" "${sources[@]}" -o "$work/qcam" "${libs[@]}" -latomic
[[ -s $work/qcam && -x $work/qcam ]] || fail 'The compiler did not produce qcam.'

python3 - "$work" "$qt_version" "$tiff_version" "$compiler_version" "$compiler_target" <<'PY'
import hashlib
import json
from pathlib import Path
import re
import sys

work = Path(sys.argv[1])
qt, tiff, compiler, target = sys.argv[2:]
for value in (qt, compiler, target, tiff or "disabled"):
    if not re.fullmatch(r"[A-Za-z0-9_.+-]+", value):
        raise SystemExit("Unexpected dependency or compiler version format.")
metadata = {
    "application": "qcam",
    "source_version": "0.7.1",
    "libcamera_version": "0.7.1",
    "qt_version": qt,
    "tiff_version": tiff or None,
    "compiler_version": compiler,
    "compiler_target": target,
    "qcam_sha256": hashlib.sha256((work / "qcam").read_bytes()).hexdigest(),
}
(work / "build-metadata.json").write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n")
PY
mv -- "$work/qcam" "$work/build-metadata.json" "$output_dir/"
echo 'Built qcam and build-metadata.json.'
