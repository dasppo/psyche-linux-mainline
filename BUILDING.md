# Building

## Kernel bundle

Use a Linux host with GNU make, Python 3.11 or newer, an AArch64 GCC
cross-toolchain (including its libc development files), `curl`, `xz`, `patch`,
`bc`, `bison`, `flex`, libelf and OpenSSL development headers, `dtc`, and `kmod`.
Run these commands from the repository root. Kernel targets run `check-source`
for source safety and shell syntax validation; they do not run the test suite:

```sh
make check-source
make -j"$(nproc)" kernel-bundle
```

Run `make preflight` separately to include the unit tests. Boot-tool integration
tests also require GNU `cpio`, `unpack_bootimg`, and Python bindings for libfdt.
Panel event tests compile a small host C fixture with `cc`. Tests report a skip
when their required tools are unavailable. `check-source` and `preflight` do
not build the kernel.

The source archive is verified against the checksum in [kernel/](kernel/).
The bundle in `out/psyche-kernel/` contains the kernel, device tree, modules,
rescue reboot helper and manifest. `BUNDLE` overrides that output location.
Use a fresh `SOURCE_CACHE` after modifying the kernel patches or staging code.
The GitHub Actions `Mainline kernel` workflow can build the same bundle.
To build the opt-in MHI startup diagnostics locally, add the diagnostic
fragment:

```sh
make -j"$(nproc)" kernel-bundle \
  EXTRA_FRAGMENT="$PWD/kernel/configs/psyche-diag.fragment"
```

This enables additional `mhi-diag` messages in the kernel log. The default
production build keeps `CONFIG_MHI_BUS_DEBUG` disabled.

During startup, the `events` file under `debugfs` for each MHI controller
includes a `Control:` line for each host-managed software control ring.
When the host is in POR and READY, `sample=ready` reports the IRQ array
index, Linux IRQ and byte offsets of both cursors. A nonempty ring also
reports the decimal event type at the host cursor. Only a state change
(type 32) includes a state field (2 for M0). The other sample statuses
indicate that no reliable head was obtained. The read never consumes an
event. Compare repeated samples with the same boot's interrupt counts and
state transitions before drawing conclusions about interrupt delivery.

For an optional passive modem observer on Debian, Ubuntu or Arch, use a
separate, unmounted staging tree with configured packages, Python 3 and
`qrtr-lookup`. Set `ROOT` to its absolute path ending in `.dpkg.*/root`
(Debian or Ubuntu) or `.pacman.*/root` (Arch). The staging parent must be
owned by the caller with mode `0700`. The distribution must match the
`etc/psyche-distro` marker.

```sh
python3 tools/install_modem_quarantine.py --distro debian "$ROOT"
```

The installer adds the observer, module blacklist, NetworkManager WWAN policy
and default-off settings. It rejects existing destinations and recognized
modem managers or activation rules. Review custom scripts, generators and
later package changes separately. It installs no firmware or service. Run
`psyche-modem-observe --boot-diagnostics` for startup diagnostics. Readiness
checks require MHI debugfs data. Normal systemd assembly omits this overlay.

To build and audit the board device tree, run `make kernel-dtb`. The output is
`out/mainline-kbuild/arch/arm64/boot/dts/qcom/sm8250-xiaomi-psyche.dtb`.
`KBUILD_OUT` overrides the build directory. This target prepares the same
kernel sources and configuration as `kernel-bundle` and builds the DTB.

The `Mainline kernel` workflow accepts `kernel-dtb` as its `target` input. Its
DTB artifact contains the device tree, resolved `.config`, source commit and
SHA-256 manifest.

The standalone DTB target also accepts `PCIE2_MSI=mbi` (workflow input
`pcie2_msi: mbi`). It selects GICv3 message-based interrupts for requester
ID `0x100` on PCI domain 2 only. This requires hardware MBI support, the
isolated SPI doorbell alias and a free range of 32 INTIDs starting at 864.
The endpoint uses the MSI address mapped by the IOMMU. The root port is
outside the map and retains its INTx wiring. PCIe0 uses DesignWare MSI.

Use a separate output directory for this variant. Its workflow artifact
name ends in `-mbi`. Check the GIC MBI range and frame at boot, the root
port's service IRQs and the endpoint's PCI MSI domain. A device tree cannot
establish that the interrupt controller implements the alias. Selecting
an external MSI map disables the integrated receiver on that port even if
the external domain is unavailable. The default `dw` selection and the
kernel bundle use the integrated receiver.

## Desktop selection

The available desktop profiles depend on the selected distribution. Alpine Linux
defaults to `kde` and supports four graphical profiles:

| Value | Alpine profile |
| --- | --- |
| `kde` | KDE Plasma from the pinned Alpine 3.24 package set (default) |
| `plasma-mobile` | KDE Plasma Mobile phone shell from the same pinned package set |
| `xfce` | Xfce 4.20 |
| `gnome` | GNOME from the pinned Alpine 3.24 package set |

Debian exposes `console` and `kde`; Ubuntu exposes `console` and `gnome`; Arch
Linux exposes `console`. All three preview distributions default to `console`,
which ships no graphical session, display manager, display-manager service or
associated daemon account:

| Distribution | Available profiles | Default |
| --- | --- | --- |
| `debian` | `console`, `kde` | `console` |
| `ubuntu` | `console`, `gnome` | `console` |
| `arch` | `console` | `console` |

Debian KDE targets Debian 13 Trixie with Plasma 6; Ubuntu GNOME targets Ubuntu
26.10 Stonking with GNOME 51. Both require a configured arm64 base; see
[the dpkg family](#the-dpkg-family).

The Alpine `plasma-mobile` profile installs `plasma-mobile` and starts the `plasma-mobile.desktop`
Wayland session, which runs `startplasmamobile` instead of the Plasma desktop
shell. It keeps the SDDM autologin session, KWin, PowerDevil, screen-locker and
remote-desktop assets of `kde`, and replaces `plasma-desktop-meta` rather than
adding the desktop shell on top of it.

Validate the default profile for a distribution, or select one explicitly:

```sh
make desktop-profile                         # Alpine KDE
make desktop-profile DISTRO=debian           # Debian console
make desktop-profile DISTRO=debian DESKTOP=kde
make desktop-profile DISTRO=ubuntu DESKTOP=gnome
make desktop-profile DISTRO=alpine DESKTOP=xfce
```

The `Rootfs profile` GitHub Actions workflow builds the four Alpine graphical
profiles and uploads the selected public package/service profile. It does not
upload a boot or rootfs image: a deployable image requires user-supplied
firmware, credentials and other inputs that must remain outside this repository.

## qcam orientation

The [qcam patch](nura_pmaports/patches/libcamera/qcam-screen-orientation.patch)
uses the negotiated camera buffer orientation and the Qt window's current
screen orientation for both the Qt preview and saved images. Camera drivers
must expose their firmware orientation and rotation controls.
The device entry point in `/usr/local/bin/qcam` supplies
`QCAM_NATIVE_ORIENTATION=portrait` for the built-in panel. The application also
accepts `landscape` for displays with that native orientation. This setting
defines the hardware reference while Qt reports the current screen rotation.

The manual [qcam workflow](.github/workflows/qcam.yml) builds the application
against Alpine's installed libcamera 0.7.1 SDK. To build using an existing
libcamera 0.7.1 source directory, apply the patch and supply a new output
directory. The development packages must provide libcamera, libcamera-base,
Qt6 Core, Gui, OpenGL, OpenGLWidgets, Widgets, moc and rcc. An installed
libtiff development package enables DNG saving.

```sh
patch --batch --forward --fuzz=0 -d "$LIBCAMERA_SOURCE" -p1 \
    < nura_pmaports/patches/libcamera/qcam-screen-orientation.patch
bash tools/build_qcam.sh "$LIBCAMERA_SOURCE" "$QCAM_OUTPUT"
```

For offline image assembly, set `PSYCHE_LIBCAMERA_OVERLAY` to the staged
`rootfs-overlay` directory from [libcamera](.github/workflows/libcamera.yml) (or
set `PSYCHE_QCAM_BINARY` to override `/usr/bin/qcam` alone). Assembly installs
those files and the rootfs audit verifies their exact bytes, owner and mode.

## Offline image assembly

Assembly requires GNU `cpio`, `fakeroot`, `e2fsprogs`, `openssh-client`,
`dropbearkey`, `readelf`, the `unpack_bootimg` tool, and Python bindings for
libfdt. The boot image itself is written by [tools/boot_image.py](tools/boot_image.py),
so a distribution `mkbootimg` that cannot run is not a problem. Alpine KDE
profiles also require host OpenSSL, AArch64 GCC
(prefix defaulting to `aarch64-linux-gnu-`), and `glib-compile-schemas`. The
compiler builds only the small RDP H.264 compatibility helper; the rootfs and
Alpine packages are installed offline. `glib-compile-schemas` generates the
architecture-independent GSettings cache required when the desktop portal
starts. Ubuntu GNOME requires host `glib-compile-schemas` and `gsettings` to
compile and inspect its desktop defaults without executing ARM64 programs.
User-settings migration also requires host `dconf` and `libglib-2.0.so.0` for
isolated validation and compilation of the editable dconf database.
Supply the following paths as environment variables:

| Variable | Input |
| --- | --- |
| `PSYCHE_ARM64_SYSROOT` | AArch64 glibc sysroot containing BusyBox, Dropbear and its shared library dependencies. |
| `PSYCHE_AUTHORIZED_KEYS` | OpenSSH-format public keys for access to the images. |
| `PSYCHE_DPKG_BASE_ROOTFS` | Arm64 Debian or Ubuntu base rootfs tarball; graphical profiles require fully configured Debian Trixie or Ubuntu Stonking packages. |
| `PSYCHE_UMTPRD_BINARY` | Arm64 `umtprd` binary used by Debian and Ubuntu builds. |
| `PSYCHE_ROOT_PASSWORD_HASH` | Optional crypt(3) hash for the root account, which enables root login on the local consoles. Omit it to keep root password-locked. |
| `PSYCHE_DESKTOP_PASSWORD_HASH` | Optional crypt(3) hash for the Debian KDE or Ubuntu GNOME desktop user (default `psyche`), independent of the root hash. Omit it to keep that account password-locked. |
| `PSYCHE_DROPBEAR_HOST_KEY` | Ed25519 host key generated with `dropbearkey -t ed25519`. |
| `PSYCHE_DTBO` | Compatible Android DTBO container with an empty overlay fixup table. |
| `PSYCHE_ALPINE_ROOTFS` | Alpine 3.24 AArch64 minirootfs archive. |
| `PSYCHE_APK_EXECUTABLE` | A host-native `apk.static` that can read the Alpine package indexes. |
| `PSYCHE_APK_CACHE` | Signed AArch64 Alpine package indexes and cached packages. It must also contain the exact APKs listed in `nura_pmaports/rootfs/modem/cached-packages.txt`. `PSYCHE_APK_EXTRA_CACHE` may supply other missing packages. |
| `PSYCHE_SSC_APK` | Compatible libssc APK trusted by the target rootfs. |
| `PSYCHE_HARDWARE_ROOT` | Staged firmware, sensor registry and FastRPC userspace payloads, laid out as they will be installed. Run `python3 tools/rootfs_hardware.py list` for the required paths. |
| `DESKTOP` | Distribution-specific desktop profile; see [Desktop selection](#desktop-selection). Alpine defaults to `kde`; Debian, Ubuntu and Arch default to `console`. `PSYCHE_DESKTOP` is accepted as an alias. |
| `CROSS_COMPILE` | Compiler prefix for the RDP helper in Alpine KDE profiles. Defaults to `aarch64-linux-gnu-`. |
| `PSYCHE_QCAM_BINARY` | Optional prebuilt AArch64 qcam executable linked against the rootfs libcamera and Qt versions. |
| `PSYCHE_LIBCAMERA_OVERLAY` | Optional prebuilt AArch64 patched libcamera `rootfs-overlay` directory (`libcamera.so.0.7.1`, `ipa_soft_simple.so`, `qcam`). |

The sensor userspace patches are in [nura_pmaports/patches/slpi/](nura_pmaports/patches/slpi/).
[pil_squash.py](tools/pil_squash.py) can combine split Qualcomm firmware into a
single ELF image. Supply inputs you are allowed to use on your device.

```sh
make assembly-preflight
install -d -m 0700 "$HOME/psyche-images"
make assemble BUNDLE="$PWD/out/psyche-kernel" ASSEMBLY_OUTPUT="$HOME/psyche-images/psyche" DESKTOP=kde
make assemble BUNDLE="$PWD/out/psyche-kernel" ASSEMBLY_OUTPUT="$HOME/psyche-images/psyche-xfce" DESKTOP=xfce
```

The output directory must not already exist. Assembly checks the bundle and
reads back the boot and ext4 images without accessing a connected device.
The selected desktop, session, display manager and package manifest are stored
inside the rootfs as `/etc/psyche-desktop-profile.json`.

Each assembled directory also contains `compatibility.json`, which binds the
kernel bundle, boot image, rootfs image, desktop profile, userspace source ID,
cmdline and hashes.
It also contains `build-inputs.json`: the base rootfs image, the package indexes
or sync databases and the package files the resolver selected, each with its
role, size and SHA-256. A rolling distribution publishes different versions of
the same package list every week, so this record is what makes a later build
comparable with a released one. `compatibility.json` binds the record by hash
and the manifest verifies it, and the record hashes into `SHA256SUMS` as well, so
a modified record fails the same way a modified image does. Verify a saved pair later with:

```sh
make release-verify MANIFEST=/path/to/psyche/compatibility.json \
  BUNDLE=/path/to/verified/psyche-kernel
```

## Charge guard

The assembled rootfs starts `psyche-charge-guard` under OpenRC supervision.
The guard checks battery voltage and temperature every two seconds. On charge
controllers that expose `input_current_limit` and support `inhibit-charge`, it
also applies a default input-current ceiling of 500000 microamps. It preserves
lower limits and verifies each write by reading the attribute again. A failed
write or invalid readback requests charge inhibition and is retried on the
next poll. Controllers without that optional attribute retain the voltage and
temperature checks.

To configure the input-current ceiling, export `PSYCHE_GUARD_MAX_INPUT_UA` in
`/etc/conf.d/psyche-charge-guard` and restart the service with
`rc-service psyche-charge-guard restart`. The accepted range is zero through
3000000 microamps. Invalid configuration falls back to the default limits.
The ceiling is enforced when the guard polls, beginning after the service
starts.

## NFC controller diagnostics

Run [nfc_genl.py](tools/nfc_genl.py) on the Linux system containing the NFC
controller. It uses Python's standard library and discovers the NFC Netlink
family at runtime. List controllers to obtain the device index, then supply
that index when enabling one.

```sh
python3 tools/nfc_genl.py list
python3 tools/nfc_genl.py up <device-index>
```

Both commands return JSON. Enabling a controller requires administrative
privileges and returns its powered state after a successful acknowledgement
and readback. Timeouts, kernel errors and incomplete replies return a nonzero
exit status. Use `--timeout <seconds>` before the command to change the default
three-second request timeout.

Assembled images install the same tool as `psyche-nfc` in `/usr/local/sbin`.

## Hardware keys

The assembled rootfs runs `psyche-keyd`, which owns the built-in power and
volume input devices:

- A short power press toggles KWin Wayland DPMS through `kscreen-doctor`, or
  GNOME Mutter's `PowerSaveMode` through the session bus. Unsupported or failed
  desktop control falls back to DRM sysfs, backlight, or framebuffer blanking.
- A power hold of `long_press_ms` runs `power_long_command`; the default is an
  orderly `/sbin/poweroff`. Both values are in `/etc/psyche-keyd.conf`.
- Volume Up/Down adjust the PipeWire default sink when available. Without
  PipeWire they fall back to the speaker and earpiece ALSA controls, capped at
  the same safe digital gains as the UCM profile. On KDE Wayland, each
  successful adjustment displays Plasma's volume OSD using the resulting
  level. ALSA percentages are relative to those capped gains; a muted
  PipeWire sink displays the muted icon. Feedback does not change the audio
  routing, unmute the sink or play a sound, and volume controls remain usable
  when the desktop OSD is unavailable. GNOME uses the same volume control path
  without an added volume OSD.
- Volume Up three times, then Volume Down three times, then Power toggles
  between the command-line console on `tty1` and the graphical session on
  the virtual terminal assigned by the display manager. The graphical session
  keeps running while the console is visible; returning activates that session
  through `loginctl` without restarting the display manager or desktop apps.
  Each volume press must follow the previous one within one second; Power must
  be pressed within three seconds after the last volume press, otherwise the
  sequence is cleared. Volume presses still use the normal volume adjustment
  path; only the final Power confirmation changes the mode.

Session locking is disabled by default with `session_lock_enabled=0`. When
enabled, the daemon requests `session_lock_command` or `loginctl lock-sessions`
before blanking. Automatic suspend and screen lock remain disabled. KDE turns
off the display after five minutes of inactivity on AC, battery, and low battery
power; Ubuntu GNOME uses a 300-second idle delay. A short Power press toggles
the display through the desktop DPMS path.

## Windows Remote Desktop

The `kde` and `plasma-mobile` profiles install KRDP and start `krdpserver` in
the logged-in Plasma Wayland session. Windows Remote Desktop connects to port
3389 to view and control that session through the KDE Remote Desktop portal.
The launcher grants access to `org.kde.krdp-server` through the session D-Bus
PermissionStore and retries if permission setup or the server fails. A
[small AArch64 compatibility helper](nura_pmaports/rootfs/desktops/kde/remote-desktop/rdp-compat-shim.c)
sets the libx264 software-encoder level to H.264 Level 5.1 and enables standard
NLA for the configured desktop account. The launcher derives a private FreeRDP
SAM file from the runtime credential so Windows can authenticate before opening
the session. Without the helper, the pinned combination can label the stream as
Level 6.2 and fail Windows NLA negotiation.

Local image assembly uses host OpenSSL to generate a per-image self-signed TLS
certificate. The first desktop session creates the username `psyche-remote`
and a random password under the user's private configuration directory. Later
starts reuse those credentials.

Show the connection details from a terminal in the desktop session:

```sh
psyche-remote-desktop-info
```

From SSH running as root, execute that helper as the desktop user so it reads
the correct home directory:

```sh
runuser -u psyche -- psyche-remote-desktop-info
```

On Windows, open **Show options**, enter the username and password, then use the
phone's Wi-Fi or USB-RNDIS IPv4 address and append `:3389` when using the
full-address field. NLA validates the credential and lets Windows request a new
password normally. Accept the self-signed certificate only after comparing its
reported SHA-256 fingerprint. The server listens on
all interfaces by design; use a trusted local network, and do not forward port
3389 from the public internet. The phone must have an active Plasma session, a
running PipeWire server and a reachable network address. The client must
support the RDP graphics pipeline with H.264.

When the phone's USB network belongs to a development VM, Windows can connect
through that VM's SSH server. Keep this tunnel open and enter
`127.0.0.1:13389` in Remote Desktop.

```powershell
ssh -N -L 13389:172.16.42.1:3389 <user>@<development-host>
mstsc.exe /v:127.0.0.1:13389
```

Server diagnostics are in `~/.local/state/psyche-krdp/server.log`. The portal
requires `/usr/share/glib-2.0/schemas/gschemas.compiled`, generated during image
assembly because cross-architecture APK installation skips package triggers.

## Distributions

The kernel bundle, the board device tree, the boot protocol and the board-facing
userspace in `shared/` are distribution independent. What differs is split along
two axes: the **family** owns the packaging model (image source, package
manager, package names, assembler, auditor) and the **init system** owns the
service supervision.

| `DISTRO` | State | Available desktop profiles (default first) | Family | Init | Packages | Adapter |
| --- | --- | --- | --- | --- | --- | --- |
| `alpine` (default) | supported | `kde`, `plasma-mobile`, `xfce`, `gnome` (`kde`) | `alpine` | OpenRC | `apk` | `nura_pmaports/rootfs`, `tools/build_mainline_rootfs.sh` |
| `debian` | preview | `console`, `kde` (`console`) | `debian` | systemd | `dpkg` | `tools/build_mainline_rootfs_dpkg.sh` |
| `ubuntu` | preview | `console`, `gnome` (`console`) | `debian` | systemd | `dpkg` | `tools/build_mainline_rootfs_dpkg.sh` |
| `arch` | preview | `console` | `arch` | systemd | `pacman` | `tools/build_mainline_rootfs_pacman.sh` |

[tools/distro_profile.py](tools/distro_profile.py) is the registry.
`make distro-profile DISTRO=<name>` validates an entry and prints whether the
distribution is `supported`, `preview` or still a `scaffold`, and `make assemble`
refuses a scaffold, naming the adapter files it still needs, instead of falling
back to another distribution. `preview` means an assembler and auditor are
available, while runtime acceptance remains specific to the selected profile
and hardware. The shared board userspace and its units are installed and
audited; the label alone does not establish desktop or sensor behavior.
Members of one family share a single assembler and auditor, and every
distribution using the same init system installs the same supervision assets,
so adding a distribution does not fork the build or the services. These preview
distributions default to `console`. For that profile the image has no graphical
session, and the systemd-family auditor rejects display-manager units,
enablement links and daemon accounts if they appear in the rootfs.

Supervision lives in [services/](services/): `services/openrc` holds the Alpine
scripts (`psyche-usb`, `psyche-keyd`, `psyche-charge-guard`, `psyche-eventd`,
`psyche-boot-success`) and `services/systemd` holds the units shared by Debian,
Ubuntu and Arch (`psyche-usb-prepare.service`, `umtprd.service`,
`psyche-usb-bind.service`, `psyche-eventd.service`, `psyche-keyd.service`,
`psyche-charge-guard.service`, `psyche-boot-success.service`) plus
`psyche-dpkg-configure.service`, which finishes on first boot the packages an
offline image could only unpack. The payload those services run lives in
`shared/rootfs/`, so both families install the same daemons and only the
supervision differs.

The boot image is shared and distribution-neutral. After mounting the rootfs
image, the initramfs proves that the image can execute by running its own
`/bin/sh` inside the chroot, which also resolves absolute `lib -> usr/lib`
symlinks against the new root instead of the initramfs. It then follows the init
the image actually ships: an image with `/bin/busybox` must have `/sbin/init`
resolve to that binary, and any other image only needs an executable
`/sbin/init`. The module directory and the kernel bundle ID are read back through
the same rootfs shell. One boot image therefore hands off to an OpenRC Alpine
image and to a systemd Debian, Ubuntu or Arch image alike.

### The dpkg family

`tools/build_mainline_rootfs_dpkg.sh` assembles Debian and Ubuntu from three
operator inputs: an arm64 base rootfs tarball (`PSYCHE_DPKG_BASE_ROOTFS`), an
arm64 `umtprd` (`PSYCHE_UMTPRD_BINARY`) and, when extra packages are requested,
a flat `.deb` pool plus a `Packages` index (`PSYCHE_DEB_CACHE`,
`PSYCHE_DEB_INDEX`, `PSYCHE_DPKG_PACKAGES`). Nothing is fetched at build time.

Assembly does not run target binaries or package maintainer scripts on the
host. For `console` images, extra packages are resolved from the index and the
base rootfs's own dpkg database by `tools/deb_closure.py`; the host's package
state is never consulted. `tools/deb_unpack.py` writes each payload and database
entry, leaving the package `unpacked`. `psyche-dpkg-configure.service` then runs
`dpkg --configure -a` on the device before the USB gadget comes up.

For graphical images, supply a fully configured native arm64 base through
`PSYCHE_DPKG_BASE_ROOTFS`: Debian 13 Trixie for `DISTRO=debian DESKTOP=kde`,
or Ubuntu 26.10 Stonking for `DISTRO=ubuntu DESKTOP=gnome`. Install the packages
in the [Debian KDE list](nura_pmaports/rootfs/desktops/kde/debian/packages.txt)
or [Ubuntu GNOME list](nura_pmaports/rootfs/desktops/gnome/ubuntu/packages.txt)
with native apt and finish package configuration and triggers before exporting
the base. The display-manager package must have created its daemon account;
assembly preserves the package-assigned numeric IDs. Both profiles reject
extra packages that would need offline unpacking and do not use the first-boot
dpkg configuration service. They default to an 8192 MiB rootfs, which can be
overridden with `PSYCHE_ROOTFS_SIZE`.

[tools/install_dpkg_desktop.py](tools/install_dpkg_desktop.py) checks the base,
configures the desktop account and MTP ownership, and installs the shared
sensor integration. Debian KDE uses Plasma Wayland, SDDM autologin and Maliit.
Ubuntu GNOME uses the native `ubuntu.desktop` Wayland session, `gdm.service`
launching `/usr/sbin/gdm3`, and the package's `gdm` account. Its existing PAM
stack is retained. GDM 51 uses `FallbackSession=ubuntu` and `XorgEnable=false`;
a saved AccountsService session takes precedence, so use a base without a
conflicting saved session for the desktop account.

The Ubuntu defaults enable GNOME's on-screen keyboard and automatic rotation,
set five-minute idle blanking, and disable automatic suspend, screen locking
and GNOME's handling of the power and volume keys. The board key daemon handles
those keys. The systemd sleep, suspend, hibernate, hybrid-sleep and
suspend-then-hibernate targets are masked. The GNOME WWAN user service and target
are masked as well; this profile does not enable modem integration. GSettings
defaults remain editable by the user. Assembly compiles the base's schemas with
the host GLib in strict mode and checks the resulting values in Ubuntu and GDM
contexts; missing schemas, unknown keys or conflicting desktop-specific
overrides fail assembly.

Run the installer only on a detached, offline staging tree that you own
exclusively from preflight through the final audit. No target session, live home
bind mount, dconf writer or second installer may access that tree during the
migration. Runtime-file checks, content comparisons and atomic rename do not
provide mutual exclusion against another writer.

During installation, the editable per-user dconf database is migrated so only
`/org/gnome/desktop/interface/scaling-factor` is set to typed `uint32 2`.
Non-target values and their serialized data are preserved. If an existing
database changes, its original bytes are retained in a same-directory
`user.backup-<sha256>` file; no backup is created when there is no existing
database to preserve. Existing `monitors.xml` is XML-validated and left untouched;
no monitor identity or layout is fabricated. This interface setting is not
Mutter's effective Wayland output scale.

Profile checks cover `/etc/dconf/profile/user`, its standard fallback locations
under `/usr/local/share` and `/usr/share`, and the standard runtime profile and
database paths. Profiles using `system-db` are rejected because their compiled
lock tables are not validated. Custom `XDG_DATA_DIRS` or `XDG_RUNTIME_DIR`
redirections and other environment-specific profile locations are outside this
migration's validation scope.

The GNOME profile adds `avahi-daemon`, `gnome-keyring`, and
`libpam-gnome-keyring` as package roots. Keep `packages.txt` entries
unversioned; select and record exact versions from the authenticated Ubuntu
arm64 package indexes used for the chosen base. The profile does not request
Evolution Data Server or ModemManager as package roots, and the resolved package
set must be checked for unintended dependencies.

The interface `scaling-factor=2` default does not set Mutter's Wayland monitor
scale. In **Settings → Displays**, select **200%**, apply it and confirm the
result for the connected display. The profile does not prescribe a display
identity or a saved monitor layout.

With the other assembly inputs set, reuse a compatible verified kernel bundle:

```sh
make assemble DISTRO=ubuntu DESKTOP=gnome \
  BUNDLE=/path/to/verified/psyche-kernel \
  ASSEMBLY_OUTPUT=/path/to/new/ubuntu-gnome
```

Selecting this desktop changes the rootfs userspace; it does not rebuild the
kernel. Bundle compatibility and readback checks still apply.

For console images that unpack packages, two details of the Debian payloads
decide whether the image boots. The systemd
package ships its units as `lib/systemd/...`, so the payload must be extracted
with `tar --keep-directory-symlink`; otherwise tar replaces the `/lib -> usr/lib`
symlink with a real directory and systemd cannot find its own units. And
`docker.io` ships a SysV init script next to its unit, which makes
`systemctl enable` run the SysV compatibility helper and try to chroot into the
image; the assembler sets `SYSTEMCTL_SKIP_SYSV=1` because the device's first-boot
`dpkg --configure -a` recreates the SysV links where they belong.

`tools/audit_dpkg_rootfs.py` reads the image back without mounting it and
requires the same board contract as the Alpine auditor (exact module payload,
gadget helper, MTP responder and its configuration, and the requested root
account password policy) plus the systemd enablement symlinks, and it rejects
OpenRC leftovers instead of tolerating them. Enabling `psyche-usb-bind.service`
pulls the other two in the order described below; the serial console uses the
distribution's own `serial-getty@ttyGS0.service`.

### The pacman family

`tools/build_mainline_rootfs_pacman.sh` assembles Arch Linux ARM from the same
kind of operator inputs: an aarch64 base rootfs tarball
(`PSYCHE_PACMAN_BASE_ROOTFS`), an arm64 `umtprd` (`PSYCHE_UMTPRD_BINARY`) and,
when extra packages are requested, a flat package directory plus the sync
databases (`PSYCHE_PACMAN_CACHE`, `PSYCHE_PACMAN_DB`, `PSYCHE_PACMAN_PACKAGES`).
Nothing is fetched at build time either.

pacman refuses a foreign-architecture package and its hooks are target
binaries, so `tools/pacman_unpack.py` extracts the payload, skips `.INSTALL` and
writes the local-database entry itself; the packages' own `sysusers.d` and
`tmpfiles.d` files are applied by systemd on the device, so no first-boot unit
is needed. The recorded entry holds `desc` and `files`, not `mtree`, so
`pacman -Q` works on the device while `pacman -Qkk`'s per-file verification does
not; an upgrade that needs `mtree` has to reinstall the package. `tools/pacman_closure.py` resolves `%DEPENDS%` through `%PROVIDES%`
against the base rootfs's local database, and verifies every package against the
`%SHA256SUM%` the sync database published before anything is unpacked. The Arch
base tarball ships a root password; the assembler locks the account unless
`PSYCHE_ROOT_PASSWORD_HASH` supplies one.

Two fidelity limits of the base tarball are worth knowing before debugging an
Arch image: its file capabilities travel as libarchive pax headers
(`LIBARCHIVE.xattr.*`), which GNU tar ignores, so `ping` and similar tools need
root instead of `cap_net_raw`; and the read-only directories the tarball ships
need `tar --delay-directory-restore` for an unprivileged builder, which the
assembler passes.

`tools/audit_pacman_rootfs.py` reads the image back and requires the shared board
contract plus a consistent local database (every unpacked package recorded under
its `name-version` directory, no `db.lck` left behind). Both systemd-family
auditors take the board checks from `tools/audit_rootfs_common.py`, so the two
packaging models cannot drift apart on what an image must contain.

`compatibility.json` records the distribution that produced the rootfs, so
images built from the same kernel bundle stay distinguishable after they leave
this checkout.

## Containers

The kernel builds in the namespaces, cgroup controllers, overlayfs, seccomp
filter and netfilter targets a container engine needs, and
[tools/assert_safety_guard.py](tools/assert_safety_guard.py) fails a build that
drops the essential ones. They are built in rather than modular because the
engine needs them before the service that would load them; `check_kernel_config`
compares every fragment line with the resolved `.config`, so an upstream rename
fails the build instead of silently removing a prerequisite.

The engine itself is opt-in. `PSYCHE_CONTAINERS=1` installs the daemon
configuration and the boot-time prerequisite check, creates `/var/lib/docker`
and enables the `docker` service:

```sh
PSYCHE_CONTAINERS=1 make assemble ...
```

On Alpine the engine packages are pinned in
[nura_pmaports/rootfs/containers/cached-packages.txt](nura_pmaports/rootfs/containers/cached-packages.txt)
and only read when the switch is on, so a default build does not require them.
Put those exact APKs into `PSYCHE_APK_CACHE`; their own dependencies have to be
in the cache or in `PSYCHE_APK_EXTRA_CACHE` as well, because assembly runs with
`--no-network`. Assembly fails rather than shipping a switch that enables
nothing when the service is absent.

On Debian 13 (trixie), `docker-cli` is a separate package: installing `docker.io`
alone does not supply `/usr/bin/docker`. For a Debian console image, explicitly
request the daemon, CLI and IPv4 legacy backend alongside the base services:

```sh
PSYCHE_CONTAINERS=1 PSYCHE_DPKG_PACKAGES="systemd systemd-sysv dbus docker.io docker-cli iptables" \
  make assemble DISTRO=debian DESKTOP=console ...
PSYCHE_CONTAINERS=1 PSYCHE_PACMAN_PACKAGES="docker" \
  make assemble DISTRO=arch ...
```

Ubuntu's package split varies by release; its `docker.io` may already include
the CLI, so use that release's index to provide `/usr/bin/docker` and `iptables`
rather than requiring a package named `docker-cli` on every Ubuntu base. Debian
KDE and Ubuntu GNOME bases must have the daemon, CLI and legacy iptables backend
installed with native apt before export; graphical assembly does not configure
offline debs.
`docker.io` on the dpkg family and `docker` on Arch pull containerd and runc in
with them. Assembly also requires and enables `docker.service`.

For dpkg images, `tools/install_dpkg_containers.py` requires an executable
regular Docker CLI and three IPv4 legacy entries (`iptables-legacy`,
`iptables-legacy-save`, `iptables-legacy-restore`) resolving inside the rootfs
to the literal `/usr/sbin/xtables-legacy-multi` executable regular file. When
offline unpacking has not created the `iptables` alternatives group, the helper
writes a minimal legacy registration directly into the target-root database and
creates the generic and selected links. An existing complete legacy registration
is switched to manual mode while preserving its priority, choice order, extra
slaves and legacy extra-slave targets; an incomplete registration fails closed.
An extra slave with an empty legacy target has both its generic and selected
links removed.
This manual state survives first-boot postinst registering the higher-priority
nft backend. The dpkg auditor checks the CLI, all three generic and alternatives
links, the selected legacy targets, and the manual alternatives database on
image readback.

All database and link paths are resolved with target-root semantics. The helper
preflights parents and conflicts before writing, requires any existing database
to be a non-symlink single-link regular file, and replaces it through one
same-directory temporary file plus `os.replace`. It never invokes host
`update-alternatives`, runs target programs, or executes package maintainer
scripts. A missing CLI/backend or selected nonempty extra-slave target must be
provided by the base or offline package closure.

The pinned Alpine list covers the engine, CLI, the buildx and compose plugins, the
OpenRC script, containerd, runc, tini and iptables. Assembly reports every
missing file in one run instead of stopping at the first one.

`/etc/docker/daemon.json` comes from `shared/rootfs/etc/docker/daemon.json` and
is shared by every distribution: it selects the `overlay2` storage driver,
`live-restore` and a size-capped `local` log driver, disables Docker's IPv6
iptables management with `ip6tables=false`, and deliberately leaves the
cgroup driver unset. This dpkg selection changes only IPv4; the existing IPv6
alternatives selection is retained. Docker then picks `systemd` when systemd is PID 1 and
`cgroupfs` otherwise, so the same file is correct for the OpenRC and the systemd
distributions instead of pinning one and breaking the other. `/usr/local/sbin/psyche-containers-check` reports each
prerequisite and runs once per boot from `/etc/local.d/containers.start`, so a
kernel built without the container fragment is diagnosable from the serial
console instead of failing inside `docker run`.

The data root is inside the rootfs image, which is a fixed-size ext4 image;
containers consume that space. Raise `PSYCHE_ROOTFS_SIZE` or move the data root
to the userdata partition before running anything large.

## USB composite gadget

The rootfs binds a single composite gadget with three functions:

| Function | Purpose | Host side |
| --- | --- | --- |
| CDC ACM | Serial console and phone debugging on `ttyGS0` | A `cdc_acm` tty such as `/dev/ttyACM0`, or a COM port on Windows |
| FunctionFS | MTP file transfer, served by `umtprd` | Mounted by the desktop file manager |
| RNDIS | Retained USB network link on `172.16.42.1` | A new Ethernet interface |

Use the CDC ACM serial console for all phone command-line and debugging sessions
(115200 baud). Transfer files through MTP. RNDIS remains available as a separate
network function.

The distribution's supervisor owns the gadget: `psyche-usb` under OpenRC on
Alpine, and the `psyche-usb-prepare`/`umtprd`/`psyche-usb-bind` units on Debian.
It assembles the configuration, mounts FunctionFS at `/dev/ffs-mtp`, starts the
responder and only then binds the controller, because FunctionFS must publish
its interface and endpoint descriptors before the host enumerates the device.
This needs `CONFIG_USB_CONFIGFS_ACM` and `CONFIG_USB_CONFIGFS_F_FS`;
`kernel/configs/psyche.fragment` sets both, so a kernel bundle built before that
change provides neither the console nor MTP and the service logs the missing
function instead of failing the boot.

The initramfs keeps binding an RNDIS-only gadget named `psyche` before
`switch_root`, so a rootfs that never reaches its services still offers the
rescue network. The supervisor leaves that gadget in place until the composite
configuration is complete, then unbinds it and binds the composite; when the
composite cannot be bound, or MTP cannot publish its endpoints, it restores the
RNDIS-only gadget. The host therefore observes one disconnect and reconnect as
the rootfs takes over, and a failed swap never costs the network.

The responder is configured with two storages, `/home/psyche/MTP` and
`/home/psyche/Pictures`, and performs file operations as the desktop user, so
uploads keep a usable owner. Treat those storages as the browsing root, not as a
security boundary: `umtprd` 1.6.8 builds paths by string concatenation and does
not reject `.` or `..` components in names sent by the host, so a peer that
crafts MTP requests can reach paths outside them. What bounds the exposure is
the responder's uid, which is the desktop user, not the storage list; do not
connect the phone to a host you would not give that account to.
`/etc/umtprd/umtprd.conf` holds the storage list and endpoint paths; the
responder log is `/var/log/umtprd.log`. The Alpine package installs the binary
as `/bin/umtprd` and a merged-`/usr` image exposes it as `/usr/bin/umtprd`, so
the service resolves either name. It runs with `loop_on_disconnect 1`, because
the gadget stays bound to the controller across a cable disconnect: a responder
that exited on unplug would leave MTP dead after the cable was reconnected until
the service was restarted.

### Account passwords

`tty1`, `ttyMSM0` and the CDC ACM port authenticate against `/etc/shadow`. The
assembler keeps the root account password-locked unless
`PSYCHE_ROOT_PASSWORD_HASH` supplies a crypt(3) hash:

```sh
export PSYCHE_ROOT_PASSWORD_HASH="$(openssl passwd -6)"
make assemble ...
```

The hash is written to the root entry, and the rootfs audit rejects an unlocked
root entry without this input. SSH stays key-only (`PermitRootLogin
prohibit-password`), so the root hash affects local root login only.

For Debian KDE and Ubuntu GNOME, the desktop account (default `psyche`) is
separate from root. Set `PSYCHE_DESKTOP_PASSWORD_HASH` to configure that account's
password; omitting it leaves the account password-locked. SDDM or GDM autologin
is configured separately, so changing the desktop password does not disable
autologin, and setting a root hash does not set the desktop user's password.
`PSYCHE_DESKTOP_USER`, `PSYCHE_DESKTOP_UID` and `PSYCHE_DESKTOP_GID` select the
regular account and its numeric IDs; defaults are `psyche`, `1000` and `1000`.
MTP storage paths and ownership follow that account.

### MTP package

Assembly runs with `--no-network` and the community index is masked, so `umtprd`
is installed from the signed package cache. Put the exact APK listed in
`nura_pmaports/rootfs/modem/cached-packages.txt` into `PSYCHE_APK_CACHE`:

```sh
curl -fL --output-dir "$PSYCHE_APK_CACHE" \
  "https://<mirror>/alpine/v3.24/community/aarch64/umtprd-1.6.8-r4.apk"
```

The daemon package alone is enough. `umtprd-openrc` is deliberately not
installed: its init script only supervises the daemon, and `psyche-usb` has to
create the gadget and mount FunctionFS before the daemon can start.

### Recovery

`rc-service psyche-usb status` reports the bound controller and `restart`
rebuilds the gadget. `stop` removes the composite gadget, which also removes the
USB network link until the next `start` or reboot; the initramfs gadget is
recreated on every boot, so a lost console never costs the rescue network.

## USB Ethernet on the host

The RNDIS function of the composite gadget, and the RNDIS-only rescue gadget,
present this link. [usb_ethernet_host.py](tools/usb_ethernet_host.py) generates
udev rules for a Linux host that owns the USB Ethernet link. Supply each gadget
personality's USB vendor ID, product ID, complete interface ancestor name,
network driver and host IPv4 address with prefix. The interface ancestor
includes the physical port, configuration and interface, for example `1-2.3:1.0`.
Obtain these values from `udevadm info --attribute-walk --path=/sys/class/net/<interface>`
on that host. The device and interface ancestors are separate entries in that
output.

The following values are synthetic examples; replace them with the identities,
addresses and absolute iproute2 `ip` path for the intended host. Repeat
`--device` for an initramfs gadget and a rootfs gadget when their identities,
drivers or addresses differ:

```sh
python3 tools/usb_ethernet_host.py --ip-command /usr/sbin/ip \
  --device 1234 abcd 1-2.3:1.0 cdc_ether 192.0.2.2/24 \
  --device 4321 dcba 1-2.3:2.0 rndis_host 198.51.100.2/24 \
  > usb-ethernet-host.rules
```

The generator only writes rules to stdout. It does not install rules, query a
device or execute network commands. Each matching network-device `add` event
sets `NM_UNMANAGED=1`, brings up the interface and replaces the requested host
address. Other addresses are retained. The queued commands use udev's final
interface name, so a changed Ethernet name or MAC does not require a new rule.
Changing USB ports or interface descriptors requires updated selectors.

Review the output before installing it as
`/etc/udev/rules.d/99-usb-ethernet-host.rules`, lexically after the host's
NetworkManager rules. Ensure later rules do not override `NM_UNMANAGED`.
Installation and `udevadm control --reload-rules` require host administrator
access. Reloading applies the rules to future `add` events; it does not
reconfigure an already present interface. These rules configure the host IPv4
link; SSH also requires a reachable peer address and a running server.

## Orderly reboot

Run `/usr/local/sbin/reboot-bootloader bootloader` as root to request a
bootloader reboot. The wrapper records a private request for the current
boot and signals BusyBox init through `/sbin/reboot`. The installed reboot
actions run OpenRC shutdown before consuming the request, unbinding bound
Qualcomm DWC3 USB controllers so Type-C/PHY state tears down cleanly, and
calling the bundle's raw reboot helper. This requires Alpine BusyBox's
separate reboot action support.

Calling the wrapper without an argument requests a normal reboot. Poweroff
uses the configured shutdown action. The RAM rescue uses the bundle's raw
helper directly because its init has no service manager.

## Boot success confirmation

The rootfs includes a B-slot confirmation service. Deployments supply a private
JSON configuration using PSYCHE_BOOT_SUCCESS_CONFIG during assembly or install it
as a root-owned file at /etc/psyche-boot-success.json with mode 0600. The required
fields are kernel_release, kernel_gnu_build_id, bundle_id, boot_sha256,
rootfs_backing, desktop_user and desktop_process. The boot checksum covers the
complete installed boot partition, and the backing file identifies the deployed
rootfs.

Set kernel_gnu_build_id to the lowercase hexadecimal GNU build ID from the
trusted matching main vmlinux or its build metadata. The service requires exactly
one matching GNU build-ID note in /sys/kernel/notes to identify the running
kernel. The bundle_id identifies the bundle manifest and is a separate value.
Do not learn the expected ID from the running system or select one of the GNU
notes found by scanning a raw Image, which can also contain an embedded vDSO ID.
Existing configurations must add this field before using the updated service;
a missing or invalid ID prevents boot confirmation.

The service waits for the configured kernel, rootfs, image, required OpenRC
services and desktop process. Once these checks pass, it marks the B-slot GPT
entry successful and keeps a persistent metadata backup. Its GPT writer
validates both copies before changing the success bit and verifies each copy
after writing. Matching deployments retain their boot retry count across
normal restarts.

Without deployment configuration, the service reports that configuration is
required and performs no marking. The generic tools/qcom_boot_success.py command
requires explicit disk, partition label and backup-directory arguments. Add
--apply to write, or omit it to inspect the proposed operation.
Create the backup parent directory first. After an interruption, reuse the
same backup directory so the writer can validate and finish its journaled
transition. If a subsequent boot has decreased only the selected partition's
retry count in both valid GPT copies, the writer first syncs that disk snapshot,
then durably replaces the journal before setting the success bit. Other metadata
changes are rejected, and a dry run leaves both the disk and journal unchanged. The service
retains unfinished metadata until confirmation succeeds and then archives it
under the current boot identifier.

## Hardware event log

The rootfs starts `psyche-eventd` to collect a small set of hardware events:

- USB device connections/disconnections and the phone's USB cable state.
- Power, Volume Up and Volume Down presses/releases, forwarded by `psyche-keyd`.
- Touch contact start/end, including the maximum simultaneous contact count.

Key auto-repeat, touch movement/coordinates, keyboard typing and the general
kernel/syslog stream are omitted. The touch observer does not take exclusive
ownership of the input device. Collection does not change key actions.

When the phone's `tty1` text console is visible, selected events are printed
there automatically. The existing desktop/console key gesture continues to
select that console. The collector does not switch virtual terminals or change
screen power. To view the same events in a terminal on the phone:

```sh
psyche-events                 # Recent events, followed live; Ctrl-C exits
psyche-events --once -n 20     # Most recent 20 events
```

The log is in `/run/psyche-events/events.log`, with a 256 KiB limit and one
rotated copy. It is cleared on reboot. To collect without printing over the
text console, set `eventd_args="--no-console"` in `/etc/conf.d/psyche-eventd` and
run `rc-service psyche-eventd restart`. `rc-service psyche-eventd stop` stops
collection; `rc-update del psyche-eventd default` disables automatic startup.
