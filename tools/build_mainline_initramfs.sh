#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Assemble the key-only RAM rescue and normal boot initramfs without compiling.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
sys=${PSYCHE_ARM64_SYSROOT:?Set PSYCHE_ARM64_SYSROOT to an ARM64 rescue sysroot}
authorized_keys=${PSYCHE_AUTHORIZED_KEYS:?Set PSYCHE_AUTHORIZED_KEYS}
host_key=${PSYCHE_DROPBEAR_HOST_KEY:?Set PSYCHE_DROPBEAR_HOST_KEY}
dtbo=${PSYCHE_DTBO:?Set PSYCHE_DTBO}
dropbearkey=${PSYCHE_DROPBEARKEY:-dropbearkey}
gnu_lib="$sys/usr/lib/aarch64-linux-gnu"

if [[ $# == 1 && $1 == --preflight ]]; then
    preflight=1
elif [[ $# == 2 ]]; then
    preflight=0
    bundle=$1
    output=$2
    release=$(<"$bundle/kernel.release")
else
    echo 'usage: build_mainline_initramfs.sh --preflight | BUNDLE OUTPUT' >&2
    exit 2
fi

work=$(mktemp -d "${output:-${TMPDIR:-/tmp}}/.initramfs.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
staging="$work/root"
mkdir -p "$staging"/{bin,sbin,etc/dropbear,root/.ssh,dev/pts,proc,sys,run,var,tmp,mnt/userdata,newroot,usr/lib/modules,usr/lib/aarch64-linux-gnu}
chmod 0755 "$staging" "$staging/etc" "$staging/etc/dropbear" "$staging/var" "$staging/mnt"
chmod 1777 "$staging/tmp"
ln -s usr/lib "$staging/lib"
ln -s ../run "$staging/var/run"
ln -s ../sbin/reboot "$staging/bin/reboot"

install -m 0755 "$sys/usr/bin/busybox" "$staging/bin/busybox"
install -m 0755 "$sys/usr/sbin/dropbear" "$staging/sbin/dropbear"
for executable in "$staging/bin/busybox" "$staging/sbin/dropbear"; do
    LC_ALL=C readelf -h "$executable" > "$work/header"
    grep -q 'Machine:.*AArch64' "$work/header"
done
applets=(sh mount cat sleep mkdir ln ip dmesg sync ls uname umount blockdev fdisk df find grep hexdump dd
         date hwclock awk sed head tail wc tr cut sort tee losetup switch_root chroot poweroff rm mv cp chmod
         readlink stat touch insmod rmmod lsmod modinfo)
for name in "${applets[@]}"; do
    ln -s busybox "$staging/bin/$name"
done

# Include the ELF loader and runtime dependency closure of every executable we
# ship. BusyBox may be linked against the sysroot's libc, and seeding the queue
# from Dropbear alone would then leave /init unable to exec /bin/busybox.
needed() { LC_ALL=C readelf -d "$1" | sed -n 's/.*(NEEDED).*\[\([^]]*\)\].*/\1/p'; }
interpreter() { LC_ALL=C readelf -l "$1" | sed -n 's/.*interpreter: \(.*\)\]/\1/p'; }
machine() { LC_ALL=C readelf -h "$1" | sed -n 's/^ *Machine: *//p'; }
executables=("$staging/bin/busybox" "$staging/sbin/dropbear")
expected_machine=$(machine "$staging/bin/busybox")
[[ -n "$expected_machine" ]] || { echo '[FAIL] Cannot read the ELF machine of the staged busybox' >&2; exit 1; }
queue=(ld-linux-aarch64.so.1 libnss_files.so.2)
# Capture the dependency list before iterating: a `while read` fed by process
# substitution cannot report that readelf failed, so an unreadable binary
# would silently contribute no libraries at all.
for executable in "${executables[@]}"; do
    needed_libs=$(needed "$executable")
    while IFS= read -r lib; do
        [[ -n "$lib" ]] || continue
        queue+=("$lib")
    done <<< "$needed_libs"
done
for ((i=0; i<${#queue[@]}; i++)); do
    lib=${queue[i]}
    [[ "$lib" =~ ^lib[a-zA-Z0-9_.+-]+$ || "$lib" == ld-linux-aarch64.so.1 ]] || exit 1
    dest="$staging/usr/lib/aarch64-linux-gnu/$lib"
    [[ -f "$dest" ]] && continue
    install -m 0755 "$gnu_lib/$lib" "$dest"
    # A library from a foreign architecture only fails on the device, after the
    # bootloader has already been handed a ramdisk that cannot exec its init.
    library_machine=$(machine "$dest")
    [[ "$library_machine" == "$expected_machine" ]] || {
        echo "[FAIL] $lib is built for ${library_machine:-an unreadable ELF machine}, but the initramfs runs $expected_machine" >&2
        exit 1
    }
    needed_libs=$(needed "$dest")
    while IFS= read -r extra; do
        [[ -n "$extra" ]] || continue
        queue+=("$extra")
    done <<< "$needed_libs"
done
ln -s aarch64-linux-gnu/ld-linux-aarch64.so.1 "$staging/usr/lib/ld-linux-aarch64.so.1"

# Verify the closure against the staged tree itself. The install loop above can
# only fail on a missing sysroot library; this catches an interpreter or NEEDED
# entry that resolved somewhere other than the paths the initramfs actually has.
for executable in "${executables[@]}"; do
    loader=$(interpreter "$executable")
    if [[ -n "$loader" && ! -e "$staging$loader" ]]; then
        echo "[FAIL] $executable needs ELF interpreter $loader, which is not staged" >&2
        exit 1
    fi
    needed_libs=$(needed "$executable")
    while IFS= read -r lib; do
        [[ -n "$lib" ]] || continue
        [[ -e "$staging/usr/lib/aarch64-linux-gnu/$lib" ]] || {
            echo "[FAIL] $executable needs $lib, which is not staged" >&2
            exit 1
        }
    done <<< "$needed_libs"
done
install -m 0755 "$root/kernel/initramfs/init" "$staging/init"
printf 'root:x:0:0:root:/root:/bin/sh\n' > "$staging/etc/passwd"
printf 'root:*:0:0:99999:7:::\n' > "$staging/etc/shadow"
printf 'root:x:0:\n' > "$staging/etc/group"
printf 'passwd: files\ngroup: files\nshadow: files\nhosts: files\n' > "$staging/etc/nsswitch.conf"
printf '/bin/sh\n' > "$staging/etc/shells"
chmod 0644 "$staging/etc/"{passwd,group,nsswitch.conf,shells}

ssh-keygen -l -f "$authorized_keys" >/dev/null
key=$("$dropbearkey" -y -f "$host_key" | awk '/^ssh-ed25519 / {print $1, $2}')
[[ -n "$key" ]]
test -s "$dtbo"
for tool in cpio gzip fdtget fdtput mkbootimg unpack_bootimg; do command -v "$tool" >/dev/null; done
if (( preflight )); then
    printf '[PASS] Rescue inputs and staged ARM64 runtime dependencies\n'
    exit 0
fi
install -m 0600 "$authorized_keys" "$staging/root/.ssh/authorized_keys"
install -m 0600 "$host_key" "$staging/etc/dropbear/host_ed25519"
install -m 0755 "$bundle/reboot-bootloader" "$staging/sbin/reboot"
install -m 0644 "$bundle/modules/lib/modules/$release/kernel/fs/f2fs/f2fs.ko" "$staging/lib/modules/"
printf '%s\n' "$release" > "$staging/etc/psyche-kernel-release"
sha256sum "$bundle/SHA256SUMS" | cut -d' ' -f1 > "$staging/etc/psyche-kernel-build-id"
printf 'psyche-mainline %s\n' "$key" > "$output/known_hosts"
if [[ -n "${PSYCHE_SPLASH_RAW:-}" ]]; then
    [[ -f "$PSYCHE_SPLASH_RAW" && ! -L "$PSYCHE_SPLASH_RAW" ]] || {
        echo '[FAIL] PSYCHE_SPLASH_RAW must be a regular file' >&2
        exit 1
    }
    install -m 0644 "$PSYCHE_SPLASH_RAW" "$staging/splash.raw"
fi
(cd "$staging" && find . -print0 | LC_ALL=C sort -z | cpio --quiet --null -o -H newc --owner 0:0 --reproducible | gzip -n -9) > "$output/psyche-initramfs.cpio.gz"
gzip -t "$output/psyche-initramfs.cpio.gz"
