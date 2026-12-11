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
if [[ ${PSYCHE_ROOTFS_PATH+x} ]]; then
    rootfs_path=$PSYCHE_ROOTFS_PATH
else
    rootfs_path=/nura/psyche/psyche-rootfs.img
fi

validate_rootfs_path() {
    # Match the init's byte rules regardless of the build host's locale. An
    # environment value cannot contain NUL; LF is path data here, not a terminator.
    local LC_ALL=C path=$1 rest component
    [[ -n "$path" && "$path" == /* && "$path" != "/" ]] || return 1
    [[ "$path" != *[[:cntrl:]]* && "$path" != *//* ]] || return 1
    rest=${path#/}
    while :; do
        component=${rest%%/*}
        [[ -n "$component" && "$component" != "." && "$component" != ".." ]] || return 1
        [[ "$rest" == */* ]] || break
        rest=${rest#*/}
    done
}

if ! validate_rootfs_path "$rootfs_path"; then
    echo '[FAIL] PSYCHE_ROOTFS_PATH must be one absolute userdata path without control characters, empty components, . or ..' >&2
    exit 1
fi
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
         date hwclock od awk sed head tail wc tr cut sort tee losetup switch_root chroot poweroff rm mv cp chmod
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
# The loader name belongs to the sysroot's libc, not to this script: a sysroot
# whose binaries ask for a different interpreter used to be staged under the
# hard-coded name, leaving a dangling /lib/ld-linux-aarch64.so.1 behind and
# failing only at the final closure check. Take the interpreter the binaries
# themselves request and require them to agree on one.
loader=
for executable in "${executables[@]}"; do
    candidate=$(interpreter "$executable")
    [[ -n "$candidate" ]] || continue
    if [[ -n "$loader" && "$candidate" != "$loader" ]]; then
        echo "[FAIL] $executable asks for ELF interpreter $candidate, but $loader was chosen for ${executables[0]}" >&2
        exit 1
    fi
    loader=$candidate
done
lib_subdir=${gnu_lib##*/}
loader_name=
if [[ -n "$loader" ]]; then
    loader_name=${loader##*/}
    sys_root=$(realpath -m -- "$sys")
    sys_loader="$sys$loader"
    [[ -f "$sys_loader" ]] || {
        echo "[FAIL] the sysroot has no $loader to stage" >&2
        exit 1
    }
    # A loader that is a symlink out of the sysroot would stage a file this
    # build never inspected for architecture or content.
    loader_real=$(realpath -e -- "$sys_loader")
    [[ "$loader_real" == "$sys_root"/* ]] || {
        echo "[FAIL] $loader resolves to $loader_real, which is outside $sys_root" >&2
        exit 1
    }
    queue=("$loader_name" libnss_files.so.2)
else
    queue=()
fi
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
    [[ "$lib" =~ ^lib[a-zA-Z0-9_.+-]+$ || "$lib" == "$loader_name" ]] || {
        echo "[FAIL] Refusing to stage $lib: not a plain library name" >&2
        exit 1
    }
    dest="$staging/usr/lib/$lib_subdir/$lib"
    [[ -f "$dest" ]] && continue
    # The loader is staged from the path the binaries resolve, so a sysroot
    # that keeps it outside usr/lib/aarch64-linux-gnu still produces a tree
    # whose interpreter path is real.
    if [[ -n "$loader_name" && "$lib" == "$loader_name" ]]; then
        install -D -m 0755 "$sys_loader" "$dest"
    else
        install -D -m 0755 "$gnu_lib/$lib" "$dest"
    fi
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
if [[ -n "$loader_name" ]]; then
    loader_dest="$staging/usr/lib/$lib_subdir/$loader_name"
    [[ -f "$loader_dest" ]] || {
        echo "[FAIL] $loader was staged but $loader_dest is missing" >&2
        exit 1
    }
    # /lib is a symlink to usr/lib in this tree, so the loader becomes
    # reachable at the path the kernel resolves without a second copy. Any
    # other interpreter directory has to point at the staged file already.
    case $loader in
        "/lib/$loader_name")
            ln -sfn "$lib_subdir/$loader_name" "$staging/usr/lib/$loader_name"
            ;;
        *)
            if [[ "$(realpath -m -- "$staging$loader")" != "$(realpath -m -- "$loader_dest")" ]]; then
                echo "[FAIL] $loader does not resolve to $loader_dest; the initramfs only provides /lib" >&2
                exit 1
            fi
            ;;
    esac
fi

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
for tool in cpio gzip fdtget fdtput unpack_bootimg; do command -v "$tool" >/dev/null; done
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
printf '%s\n' "$rootfs_path" > "$staging/etc/psyche-rootfs-path"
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
