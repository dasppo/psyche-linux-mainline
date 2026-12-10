#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Assemble a Debian-family rootfs offline from a base rootfs tarball.
#
# The kernel bundle, the board userspace in shared/ and the systemd units in
# services/systemd are the same ones the Alpine image uses; what this script
# replaces is the packaging model. It never runs a package's maintainer script,
# because those are target-architecture binaries: packages are unpacked into the
# image's dpkg database and the first-boot unit finishes them on the device.
set -euo pipefail
umask 022

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
shared="$root/shared/rootfs"
services="$root/services/systemd"
desktop=${DESKTOP:-${PSYCHE_DESKTOP:-kde}}
distro=${DISTRO:-${PSYCHE_DISTRO:-debian}}
python3 "$root/tools/desktop_profile.py" validate "$desktop" >/dev/null
case $distro in
    debian|ubuntu) ;;
    *) printf '[FAIL] The dpkg assembler does not serve %s\n' "$distro" >&2; exit 2 ;;
esac

base=${PSYCHE_DPKG_BASE_ROOTFS:?Set PSYCHE_DPKG_BASE_ROOTFS to an arm64 base rootfs tarball}
umtprd_binary=${PSYCHE_UMTPRD_BINARY:?Set PSYCHE_UMTPRD_BINARY to an arm64 umtprd}
hardware=${PSYCHE_HARDWARE_ROOT:?Set PSYCHE_HARDWARE_ROOT}
authorized_keys=${PSYCHE_AUTHORIZED_KEYS:?Set PSYCHE_AUTHORIZED_KEYS}
pool=${PSYCHE_DEB_CACHE:-}
index=${PSYCHE_DEB_INDEX:-}
requested=${PSYCHE_DPKG_PACKAGES:-}
img_size=${PSYCHE_ROOTFS_SIZE:-4608M}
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
    echo 'usage: [DISTRO=debian|ubuntu] build_mainline_rootfs_dpkg.sh --preflight | BUNDLE OUTPUT' >&2
    exit 2
fi

require_file() { [[ -s "$1" ]] || { printf '[FAIL] Missing input: %s\n' "$1" >&2; exit 1; }; }
require_file "$base"
require_file "$umtprd_binary"
require_file "$authorized_keys"
for rel in usr/local/sbin/psyche-usb-gadget etc/umtprd/umtprd.conf; do
    require_file "$shared/$rel"
done
for unit in psyche-usb-prepare.service umtprd.service psyche-usb-bind.service \
            psyche-dpkg-configure.service; do
    require_file "$services/etc/systemd/system/$unit"
done
if [[ $containers == 1 ]]; then
    require_file "$shared/etc/docker/daemon.json"
fi
# A responder for the wrong architecture only fails after the image is flashed,
# when the gadget cannot start. Read the header now instead.
LC_ALL=C readelf -h "$umtprd_binary" | grep -q 'Machine:.*AArch64' || {
    printf '[FAIL] %s is not an AArch64 executable\n' "$umtprd_binary" >&2; exit 1; }
python3 "$root/tools/rootfs_hardware.py" check "$hardware"
if [[ -n $requested ]]; then
    [[ -n $pool && -n $index ]] || {
        printf '[FAIL] PSYCHE_DPKG_PACKAGES needs PSYCHE_DEB_CACHE and PSYCHE_DEB_INDEX\n' >&2
        exit 1; }
    require_file "$index"
fi

if (( preflight )); then
    printf '[PASS] %s base rootfs, responder, units and board userspace inputs\n' "$distro"
    exit 0
fi

work=$(mktemp -d "$output/.dpkg.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
rootfs="$work/root"
mkdir -p "$rootfs"
# The base tarball is extracted as the builder: ownership is normalised to root
# in the image-building step, which is the only place that can set it.
tar -xpf "$base" -C "$rootfs" --no-same-owner --numeric-owner
[[ -f "$rootfs/var/lib/dpkg/status" ]] || {
    printf '[FAIL] %s is not a dpkg rootfs: no var/lib/dpkg/status\n' "$base" >&2; exit 1; }

unpacked=0
if [[ -n $requested ]]; then
    mapfile -t debs < <(python3 "$root/tools/deb_closure.py" \
        --index "$index" --pool "$pool" --status "$rootfs/var/lib/dpkg/status" \
        --arch arm64 --plan "$work/deb-plan.json" \
        $(printf -- '--request %s ' $requested))
    if (( ${#debs[@]} )); then
        # dpkg --unpack runs preinst, which is a target binary: it either cannot
        # chroot or cannot exec. Unpack the payload and the database entry
        # directly and leave the package unpacked, which is what the first-boot
        # unit finishes on the device.
        python3 "$root/tools/deb_unpack.py" "$rootfs" "${debs[@]}"
        unpacked=1
    fi
fi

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
            psyche-boot-success.service; do
    install -m 0644 "$services/etc/systemd/system/$unit" "$rootfs/etc/systemd/system/$unit"
done
if [[ -n ${PSYCHE_BOOT_SUCCESS_CONFIG:-} ]]; then
    require_file "$PSYCHE_BOOT_SUCCESS_CONFIG"
    install -D -m 0600 "$PSYCHE_BOOT_SUCCESS_CONFIG" "$rootfs/etc/psyche-boot-success.json"
fi
if (( unpacked )); then
    install -m 0644 "$services/etc/systemd/system/psyche-dpkg-configure.service" \
        "$rootfs/etc/systemd/system/psyche-dpkg-configure.service"
fi

install -D -m 0755 "$bundle/reboot-bootloader" "$rootfs/usr/local/libexec/psyche-reboot-raw"
install -D -m 0600 "$authorized_keys" "$rootfs/root/.ssh/authorized_keys"
printf '%s\n' "$distro" > "$rootfs/etc/psyche-distro"
printf '%s\n' "$build_id" > "$rootfs/etc/psyche-kernel-build-id"
printf 'psyche\n' > "$rootfs/etc/hostname"
printf 'Xiaomi 12X (psyche / SM8250-AC) - %s mainline Linux %s\n' "$distro" "$release" \
    > "$rootfs/etc/motd"

# /lib is a symlink to usr/lib on a merged-/usr base, so the module tree lands
# where the kernel looks for it and the audit compares the same path.
test ! -e "$rootfs/lib/modules"
cp -a -- "$bundle/modules/lib/modules" "$rootfs/lib/"

# Supervision: systemd resolves the units offline through --root, which writes
# the same enablement symlinks a running system would.
enable_units=(psyche-usb-prepare.service umtprd.service psyche-usb-bind.service
              psyche-eventd.service psyche-keyd.service psyche-charge-guard.service
              psyche-boot-success.service)
(( unpacked )) && enable_units+=(psyche-dpkg-configure.service)
systemctl --root="$rootfs" enable "${enable_units[@]}"
# getty@ starts when the gadget creates the tty, so the serial console needs no
# wrapper process on this family: systemd's own template binds to the device.
systemctl --root="$rootfs" enable getty@ttyGS0.service

if [[ $containers == 1 ]]; then
    if [[ ! -e "$rootfs/usr/lib/systemd/system/docker.service" &&
          ! -e "$rootfs/lib/systemd/system/docker.service" ]]; then
        printf '[FAIL] PSYCHE_CONTAINERS=1 but docker.service is not installed in the base rootfs\n' >&2
        exit 1
    fi
    install -D -m 0644 "$shared/etc/docker/daemon.json" "$rootfs/etc/docker/daemon.json"
    install -d -m 0710 "$rootfs/var/lib/docker"
    systemctl --root="$rootfs" enable docker.service
fi

FAKEROOTDONTTRYCHOWN=1 fakeroot bash -euo pipefail -c '
    chown -R 0:0 "$1"
    chmod 0755 "$1"
    chmod 1777 "$1/tmp"
    chmod 0700 "$1/root"
    chmod 0600 "$1/root/.ssh/authorized_keys"
    chmod 0640 "$1/etc/shadow" 2>/dev/null || true
    mkfs.ext4 -q -F -b 4096 -L "psyche-$2" -d "$1" "$3" "$4"
' _ "$rootfs" "$distro" "$image" "$img_size"

e2fsck -fn "$image"
python3 "$root/tools/audit_dpkg_rootfs.py" "$image" "$bundle" \
    --distro "$distro" --containers "$containers" \
    --root-password-hash "$root_password_hash"
chmod 0600 "$image"
