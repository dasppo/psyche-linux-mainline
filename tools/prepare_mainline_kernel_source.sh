#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Verify the pinned archive before expanding the one active Linux tree.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cache=$1
dest="$cache/linux-7.2-mainline"
[[ ! -L "$dest" ]]
if [[ -s "$dest/Kconfig" && -f "$dest/.psyche-source.sha256" ]] &&
    cmp -s "$dest/.psyche-source.sha256" "$root/kernel/linux-7.2.sha256"; then
    exit 0
fi
if [[ -e "$dest" ]]; then
    printf '[FAIL] Unverified kernel source: %s\n' "$dest" >&2
    exit 1
fi
mkdir -p "$cache"
work=$(mktemp -d "$cache/.linux-7.2-mainline.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
if [[ ! -f "$cache/linux-7.2.tar.xz" ]]; then
    curl --fail --silent --show-error --location --retry 3 \
        https://cdn.kernel.org/pub/linux/kernel/v7.x/linux-7.2.tar.xz -o "$work/linux-7.2.tar.xz"
    (cd "$work" && sha256sum -c "$root/kernel/linux-7.2.sha256")
    mv -n -- "$work/linux-7.2.tar.xz" "$cache/linux-7.2.tar.xz"
fi
(cd "$cache" && sha256sum -c "$root/kernel/linux-7.2.sha256")
tar -xf "$cache/linux-7.2.tar.xz" -C "$work"
test -s "$work/linux-7.2/Kconfig"
cp -- "$root/kernel/linux-7.2.sha256" "$work/linux-7.2/.psyche-source.sha256"
mv -nT -- "$work/linux-7.2" "$dest"
test -s "$dest/Kconfig"
