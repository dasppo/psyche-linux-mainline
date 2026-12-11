# Component licenses and third-party notices

Licenses are assigned by component. Existing copyright and SPDX notices apply
to the files that carry them. This notice does not change the license of any
upstream work.

## Linux

The board device tree, kernel configuration fragment, board drivers, Linux
patches and [kernel staging script](tools/stage_mainline_kernel.py) are
distributed under the [GNU General Public License, version 2 only](LICENSES/GPL-2.0.txt)
(`GPL-2.0-only`). The staging script contains edits applied to Linux source files.
The patches modify [Linux](https://www.kernel.org/); the affected upstream
files retain their license and copyright notices. The
[CAMSS C-PHY patch](kernel/patches/0006-camss-cphy-sm8250.patch) adapts
[work by David Heidelberg and Petr Hodina](https://codeberg.org/sdm845/linux/commits/branch/b4/qcom-cphy).
The PM8150B driver retains Teguh Sobirin's copyright notice.

## Standalone tools, tests and build orchestration

Files marked `GPL-3.0-only`, including standalone build, verification and
offline assembly tools, tests, the desktop profiles, the [Makefile](Makefile)
and the [GitHub Actions workflows](.github/workflows/), are distributed under
the [GNU General Public License, version 3 only](LICENSES/GPL-3.0.txt).
These tools run separately from the Linux kernel; the files they build retain
their applicable licenses.

## Distribution adapters

[shared/rootfs/](shared/rootfs/) holds board-facing userspace that every
distribution installs: the composite gadget helper, the serial console wrapper
and the MTP responder configuration. [services/](services/) holds the service
supervision assets, grouped by init system and shared by every distribution that
uses it. [nura_pmaports/rootfs/](nura_pmaports/rootfs/) holds distribution and
desktop packaging adapters. All of them, and the
[distribution registry](tools/distro_profile.py), are distributed under the
[GNU General Public License, version 3 only](LICENSES/GPL-3.0.txt)
(`GPL-3.0-only`).

## Qualcomm sensor userspace

The [hexagonrpc patch](nura_pmaports/patches/slpi/hexagonrpc-pr27-write-registry.patch)
includes [the write support contributed by Fady](https://github.com/linux-msm/hexagonrpc/pull/27).
The upstream files credit the Sensor Shell Contributors.
The [libssc patch](nura_pmaports/patches/slpi/libssc-registry-no-nested-uid.patch)
modifies [libssc](https://codeberg.org/DylanVanAssche/libssc) by Dylan Van Assche.
Both patches retain the upstream terms of the
[GNU General Public License, version 3](LICENSES/GPL-3.0.txt) or later.

## Desktop session integration

The [qcam orientation patch](nura_pmaports/patches/libcamera/qcam-screen-orientation.patch)
modifies the qcam application in [libcamera](https://github.com/libcamera-org/libcamera).
The affected files retain Google Inc.'s copyright notice and the
[GNU General Public License, version 2](LICENSES/GPL-2.0.txt) or later.

The [IMX766 sensor helper patch](nura_pmaports/patches/libcamera/imx766-sensor-helper.patch)
modifies `camera_sensor_helper.cpp`, `camera_sensor_properties.cpp` and `soft_simple.cpp`
in [libcamera](https://github.com/libcamera-org/libcamera).
The affected files retain Google Inc.'s and Linaro Ltd.'s copyright notices and
the GNU Lesser General Public License, version 2.1 or later (`LGPL-2.1-or-later`).

The [SDDM OpenRC service](nura_pmaports/rootfs/desktops/kde/sddm.initd) is
derived from Alpine aports `community/sddm/sddm.initd` and retains the
[GNU General Public License, version 2](LICENSES/GPL-2.0.txt) or later.
