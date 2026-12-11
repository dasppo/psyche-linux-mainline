#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Assemble an Arch-family rootfs offline from a base rootfs tarball.
#
# The kernel bundle, the board userspace in shared/ and the systemd units in
# services/systemd are the same ones every systemd image uses; what this script
# replaces is the packaging model. It never runs pacman: pacman refuses a
# foreign-architecture package and its hooks are target binaries. Packages are
# extracted and recorded in the local database instead, and the packages' own
# sysusers/tmpfiles files are applied by systemd at boot.
set -euo pipefail
umask 022
# Ownership and modes in a rootfs image belong to the distribution, not to the
# builder: the whole assembly runs inside one fakeroot session so that the base
# tarball's numeric owners, the packages' setuid/setgid modes and the files this
# script creates all reach mkfs.ext4 -d unchanged. A plain extraction cannot do
# this: Arch ships usr/lib/dbus-daemon-launch-helper as mode 0710 root:dbus,
# which an unprivileged builder cannot even read.
if [[ -z ${FAKEROOTKEY:-} ]]; then
    exec env FAKEROOTDONTTRYCHOWN=1 fakeroot -- bash "${BASH_SOURCE[0]}" "$@"
fi

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
shared="$root/shared/rootfs"
services="$root/services/systemd"
distro=${DISTRO:-${PSYCHE_DISTRO:-arch}}
default_desktop=$(python3 "$root/tools/distro_profile.py" default-desktop "$distro")
desktop=${DESKTOP:-${PSYCHE_DESKTOP:-$default_desktop}}
python3 "$root/tools/distro_profile.py" validate-desktop "$distro" "$desktop" >/dev/null
case $distro in
    arch) ;;
    *) printf '[FAIL] The pacman assembler does not serve %s\n' "$distro" >&2; exit 2 ;;
esac

base=${PSYCHE_PACMAN_BASE_ROOTFS:?Set PSYCHE_PACMAN_BASE_ROOTFS to an aarch64 base rootfs tarball}
umtprd_binary=${PSYCHE_UMTPRD_BINARY:?Set PSYCHE_UMTPRD_BINARY to an aarch64 umtprd}
hardware=${PSYCHE_HARDWARE_ROOT:?Set PSYCHE_HARDWARE_ROOT}
authorized_keys=${PSYCHE_AUTHORIZED_KEYS:?Set PSYCHE_AUTHORIZED_KEYS}
pool=${PSYCHE_PACMAN_CACHE:-}
databases=${PSYCHE_PACMAN_DB:-}
requested=${PSYCHE_PACMAN_PACKAGES:-}
img_size=${PSYCHE_ROOTFS_SIZE:-$(python3 "$root/tools/desktop_profile.py" property "$desktop" rootfs_size)}
containers=${PSYCHE_CONTAINERS:-0}
root_password_hash=${PSYCHE_ROOT_PASSWORD_HASH:-}
case $containers in
    0|1) ;;
    *) printf '[FAIL] PSYCHE_CONTAINERS must be 0 or 1, not %s\n' "$containers" >&2; exit 2 ;;
esac

if [[ $# == 1 && $1 == --preflight ]]; then
    preflight=1
elif [[ $# == 2 ]]; then
    preflight=0
    bundle=$1
    output=$2
    image="$output/psyche-rootfs.img"
    release=$(<"$bundle/kernel.release")
    build_id=$(sha256sum "$bundle/SHA256SUMS" | cut -d' ' -f1)
else
    echo 'usage: [DISTRO=arch] build_mainline_rootfs_pacman.sh --preflight | BUNDLE OUTPUT' >&2
    exit 2
fi

require_file() { [[ -s "$1" ]] || { printf '[FAIL] Missing input: %s\n' "$1" >&2; exit 1; }; }
require_file "$base"
require_file "$umtprd_binary"
require_file "$authorized_keys"
for rel in usr/local/sbin/psyche-usb-gadget etc/umtprd/umtprd.conf; do
    require_file "$shared/$rel"
done
for unit in psyche-usb-prepare.service umtprd.service psyche-usb-bind.service; do
    require_file "$services/etc/systemd/system/$unit"
done
if [[ $containers == 1 ]]; then
    require_file "$shared/etc/docker/daemon.json"
fi
# A responder for the wrong architecture only fails after the image is flashed,
# when the gadget cannot start. Read the header now as well.
LC_ALL=C readelf -h "$umtprd_binary" | grep -q 'Machine:.*AArch64' || {
    printf '[FAIL] %s is not an AArch64 executable\n' "$umtprd_binary" >&2; exit 1; }
python3 "$root/tools/rootfs_hardware.py" check "$hardware"
if [[ -n $requested ]]; then
    [[ -n $pool && -n $databases ]] || {
        printf '[FAIL] PSYCHE_PACMAN_PACKAGES needs PSYCHE_PACMAN_CACHE and PSYCHE_PACMAN_DB\n' >&2
        exit 1; }
fi

if (( preflight )); then
    printf '[PASS] %s base rootfs, responder, units and board userspace inputs\n' "$distro"
    exit 0
fi

work=$(mktemp -d "$output/.pacman.XXXXXX")
# A base tarball can carry read-only directories, and removing a file needs
# write permission on its directory: make the staging tree writable first.
trap 'chmod -R u+w -- "$work" 2>/dev/null; rm -rf -- "$work"' EXIT
rootfs="$work/root"
mkdir -p "$rootfs"
# The base tarball is extracted as the builder: ownership is normalised to root
# in the image-building step, which is the only place that can set it.
# --delay-directory-restore: a base tarball can carry a read-only directory
# (Arch ships /etc/ca-certificates/extracted as 0555) whose children would
# then fail to extract before the directory mode is restored. Owners and
# modes are applied to the fakeroot database, not to the real files, so a
# file the distribution marks unreadable still reaches the image.
tar -xpf "$base" -C "$rootfs" --numeric-owner --delay-directory-restore \
    --keep-directory-symlink
[[ -d "$rootfs/var/lib/pacman/local" ]] || {
    printf '[FAIL] %s is not a pacman rootfs: no var/lib/pacman/local\n' "$base" >&2; exit 1; }

unpacked=0
if [[ -n $requested ]]; then
    database_arguments=()
    for database in $databases; do
        require_file "$database"
        database_arguments+=(--db "$database")
    done
    mapfile -t packages < <(python3 "$root/tools/pacman_closure.py" \
        "${database_arguments[@]}" --pool "$pool" \
        --local "$rootfs/var/lib/pacman/local" --plan "$work/pacman-plan.json" \
        $(printf -- '--request %s ' $requested))
    if (( ${#packages[@]} )); then
        python3 "$root/tools/pacman_unpack.py" "$rootfs" "${packages[@]}" \
            --plan "$work/pacman-plan.json" --install-date "$(date +%s)" >/dev/null
        unpacked=1
    fi
fi

# Arch is a rolling distribution: the same package list yields different
# versions next week. Record the sync databases and the packages the resolver
# selected so a later build can be compared against this one.
input_arguments=(--input "base=$base")
for database in $databases; do
    input_arguments+=(--input "database=$database")
done
for package in ${packages[@]+"${packages[@]}"}; do
    input_arguments+=(--input "package=$package")
done
python3 "$root/tools/build_inputs.py" --output "$output" --family pacman \
    --distro "$distro" "${input_arguments[@]}" >/dev/null

# Board userspace is distribution independent and lives in shared/; only the
# supervision differs, which is why the units below come from services/systemd.
for relative in usr/local/sbin/psyche-usb-gadget usr/local/sbin/psyche-keyd \
                usr/local/sbin/psyche-session-switch usr/local/sbin/psyche-charge-guard \
                usr/local/sbin/psyche-eventd usr/local/sbin/psyche-boot-success \
                usr/local/sbin/reboot-bootloader usr/local/bin/psyche-events; do
    install -D -m 0755 "$shared/$relative" "$rootfs/$relative"
done
install -D -m 0644 "$shared/etc/umtprd/umtprd.conf" "$rootfs/etc/umtprd/umtprd.conf"
install -D -m 0644 "$shared/etc/psyche-keyd.conf" "$rootfs/etc/psyche-keyd.conf"
# The boot-success helper imports the board library from ../lib/psyche.
install -D -m 0644 "$root/tools/qcom_boot_success.py" \
    "$rootfs/usr/local/lib/psyche/qcom_boot_success.py"
install -D -m 0755 "$umtprd_binary" "$rootfs/usr/bin/umtprd"
install -d -m 0755 "$rootfs/etc/systemd/system"
for unit in psyche-usb-prepare.service umtprd.service psyche-usb-bind.service \
            psyche-eventd.service psyche-keyd.service psyche-charge-guard.service \
            psyche-boot-success.service psyche-reboot-prepare.service; do
    install -m 0644 "$services/etc/systemd/system/$unit" "$rootfs/etc/systemd/system/$unit"
done
if [[ -n ${PSYCHE_BOOT_SUCCESS_CONFIG:-} ]]; then
    require_file "$PSYCHE_BOOT_SUCCESS_CONFIG"
    install -D -m 0600 "$PSYCHE_BOOT_SUCCESS_CONFIG" "$rootfs/etc/psyche-boot-success.json"
fi

install -D -m 0755 "$bundle/reboot-bootloader" "$rootfs/usr/local/libexec/psyche-reboot-raw"
install -D -m 0600 "$authorized_keys" "$rootfs/root/.ssh/authorized_keys"
printf '%s\n' "$distro" > "$rootfs/etc/psyche-distro"
printf '%s\n' "$build_id" > "$rootfs/etc/psyche-kernel-build-id"
printf 'psyche\n' > "$rootfs/etc/hostname"
printf 'Xiaomi 12X (psyche / SM8250-AC) - %s mainline Linux %s\n' "$distro" "$release" \
    > "$rootfs/etc/motd"

# The Arch base tarball ships a root password; the console is key-only, so the
# account is locked unless a hash was supplied for this build.
python3 - "$rootfs/etc/shadow" "$root_password_hash" <<'PY'
import sys
from pathlib import Path
shadow = Path(sys.argv[1])
password = sys.argv[2] or "!"
lines = shadow.read_text().splitlines()
for index, line in enumerate(lines):
    if line.startswith("root:"):
        fields = line.split(":")
        fields[1] = password
        lines[index] = ":".join(fields)
        break
else:
    raise SystemExit("[FAIL] /etc/shadow has no root entry")
shadow.write_text("\n".join(lines) + "\n")
PY

# /lib is a symlink to usr/lib on a merged-/usr base, so the module tree lands
# where the kernel looks for it and the audit compares the same path. A base
# tarball may ship its own kernel's module metadata (Arch Linux ARM does); the
# image boots the bundle, so that tree is replaced instead of merged with it.
if [[ -e $rootfs/lib/modules ]]; then
    printf '[INFO] replacing the base module tree: %s\n' \
        "$(find "$rootfs/lib/modules" -mindepth 1 -maxdepth 1 -printf '%f ')" >&2
    rm -rf -- "$rootfs/lib/modules"
fi
cp -a -- "$bundle/modules/lib/modules" "$rootfs/lib/"

# Supervision: systemd resolves the units offline through --root, which writes
# the same enablement symlinks a running system would.
enable_units=(psyche-usb-prepare.service umtprd.service psyche-usb-bind.service
              psyche-eventd.service psyche-keyd.service psyche-charge-guard.service
              psyche-boot-success.service psyche-reboot-prepare.service)
SYSTEMCTL_SKIP_SYSV=1 systemctl --root="$rootfs" enable "${enable_units[@]}"
# getty@ starts when the gadget creates the tty, so the serial console needs no
# wrapper process on this family: systemd's own template binds to the device.
SYSTEMCTL_SKIP_SYSV=1 systemctl --root="$rootfs" enable getty@ttyGS0.service

if [[ $containers == 1 ]]; then
    if [[ ! -e "$rootfs/usr/lib/systemd/system/docker.service" &&
          ! -e "$rootfs/lib/systemd/system/docker.service" ]]; then
        printf '[FAIL] PSYCHE_CONTAINERS=1 but docker.service is not installed in the base rootfs\n' >&2
        exit 1
    fi
    install -D -m 0644 "$shared/etc/docker/daemon.json" "$rootfs/etc/docker/daemon.json"
    install -d -m 0710 "$rootfs/var/lib/docker"
    SYSTEMCTL_SKIP_SYSV=1 systemctl --root="$rootfs" enable docker.service
fi

# The base tarball already carries the distribution's owners and modes; only the
# paths this script owns are normalised, and everything happens in the fakeroot
# session opened at the top of this script.
chmod 0755 "$rootfs"
chmod 1777 "$rootfs/tmp"
chmod 0700 "$rootfs/root"
chmod 0600 "$rootfs/root/.ssh/authorized_keys"
mkfs.ext4 -q -F -b 4096 -L "psyche-$distro" -d "$rootfs" "$image" "$img_size"

e2fsck -fn "$image"
require_arguments=()
if (( unpacked )); then
    mapfile -t required < <(python3 -c 'import json,sys
plan = json.load(open(sys.argv[1]))
print("\n".join(sorted(plan)))' "$work/pacman-plan.json")
    for name in "${required[@]}"; do require_arguments+=(--require "$name"); done
fi
python3 "$root/tools/audit_pacman_rootfs.py" "$image" "$bundle" \
    --distro "$distro" --desktop "$desktop" --containers "$containers" \
    --root-password-hash "$root_password_hash" "${require_arguments[@]}"
chmod 0600 "$image"
