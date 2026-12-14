# SPDX-License-Identifier: GPL-3.0-only
SHELL := /bin/bash
.DEFAULT_GOAL := help

SOURCE_CACHE ?= $(CURDIR)/out/sources
KERNEL_SRC := $(SOURCE_CACHE)/linux-7.2-mainline
KBUILD_OUT ?= $(CURDIR)/out/mainline-kbuild
# Kbuild resolves O= against the kernel source tree, so a relative override
# would write outside this checkout. Normalize before it reaches -C.
override KBUILD_OUT := $(abspath $(KBUILD_OUT))
BUNDLE ?= $(CURDIR)/out/psyche-kernel
ASSEMBLY_OUTPUT ?=
# PSYCHE_DESKTOP is the name the assembly scripts read; the registry supplies a
# distro-specific default when the caller did not select a profile.
DISTRO ?= $(or $(PSYCHE_DISTRO),alpine)
DESKTOP ?= $(or $(PSYCHE_DESKTOP),$(shell $(PYTHON) tools/distro_profile.py default-desktop "$(DISTRO)"))
MANIFEST ?=
CROSS_COMPILE ?= aarch64-linux-gnu-
PYTHON ?= python3

export PYTHONDONTWRITEBYTECODE := 1

BOARD := sm8250-xiaomi-psyche
FRAGMENT := $(CURDIR)/kernel/configs/psyche.fragment
EXTRA_FRAGMENT ?=
PCIE2_MSI ?= dw
ifneq ($(PCIE2_MSI),dw)
ifneq ($(PCIE2_MSI),mbi)
$(error PCIE2_MSI must be dw or mbi)
endif
ifneq ($(MAKECMDGOALS),kernel-dtb)
$(error PCIE2_MSI=mbi is available only with the standalone kernel-dtb target)
endif
endif
KBUILD = $(MAKE) -C "$(KERNEL_SRC)" O="$(KBUILD_OUT)" ARCH=arm64 CROSS_COMPILE="$(CROSS_COMPILE)" LOCALVERSION=

.PHONY: help check-source preflight stage-kernel kernel-config kernel-dtb kernel-bundle desktop-profile distro-profile boot-image assembly-preflight assemble release-verify

help:
	@printf '%s\n' 'Xiaomi 12X mainline Linux' \
	  '  make check-source      Safety and shell syntax checks (no compilation or tests)' \
	  '  make preflight         Source checks and unit tests (no kernel compilation)' \
	  '  make stage-kernel      Verify/extract Linux and stage board sources' \
	  '  make kernel-dtb        Build and audit the board device tree' \
	  '  make kernel-bundle     Build and verify the ARM64 kernel bundle' \
	  '  make desktop-profile   Validate the desktop available for DISTRO (default: distro profile)' \
	  '  make distro-profile    Validate DISTRO=alpine|debian|ubuntu|arch (default: alpine)' \
	  '  make boot-image BUNDLE=<directory> ASSEMBLY_OUTPUT=<new-directory>' \
	  '  make assembly-preflight   Check offline image inputs' \
	  '  make assemble BUNDLE=<directory> ASSEMBLY_OUTPUT=<new-directory> [DESKTOP=profile] [DISTRO=alpine|debian|ubuntu|arch]' \
	  '  make release-verify MANIFEST=<compatibility.json> [BUNDLE=<directory>]' \
	  '  See BUILDING.md for requirements.'

check-source:
	@$(PYTHON) tools/assert_safety_guard.py
	@for script in tools/*.sh; do bash -n "$$script" || exit; done
	@sh -n kernel/initramfs/init

preflight: check-source
	@$(PYTHON) -m unittest discover -s tests -v

stage-kernel:
	@bash tools/prepare_mainline_kernel_source.sh "$(SOURCE_CACHE)"
	@$(PYTHON) tools/stage_mainline_kernel.py --pcie2-msi "$(PCIE2_MSI)" "$(KERNEL_SRC)"

kernel-config: check-source stage-kernel
	@mkdir -p "$(KBUILD_OUT)"
	+$(KBUILD) defconfig
	@if [[ -n "$(EXTRA_FRAGMENT)" ]]; then \
	  extra="$(abspath $(EXTRA_FRAGMENT))"; \
	  cd "$(KERNEL_SRC)" && ARCH=arm64 CROSS_COMPILE="$(CROSS_COMPILE)" \
	    bash scripts/kconfig/merge_config.sh -m -O "$(KBUILD_OUT)" "$(KBUILD_OUT)/.config" "$(FRAGMENT)" "$$extra"; \
	else \
	  cd "$(KERNEL_SRC)" && ARCH=arm64 CROSS_COMPILE="$(CROSS_COMPILE)" \
	    bash scripts/kconfig/merge_config.sh -m -O "$(KBUILD_OUT)" "$(KBUILD_OUT)/.config" "$(FRAGMENT)"; \
	fi
	+$(KBUILD) olddefconfig
	@if [[ -n "$(EXTRA_FRAGMENT)" ]]; then \
	  $(PYTHON) tools/check_kernel_config.py --override "$(abspath $(EXTRA_FRAGMENT))" "$(FRAGMENT)" "$(KBUILD_OUT)/.config"; \
	else \
	  $(PYTHON) tools/check_kernel_config.py "$(FRAGMENT)" "$(KBUILD_OUT)/.config"; \
	fi

kernel-dtb: kernel-config
	+$(KBUILD) qcom/$(BOARD).dtb
	@$(PYTHON) tools/audit_mainline_dtb.py --pcie2-msi "$(PCIE2_MSI)" "$(KBUILD_OUT)/arch/arm64/boot/dts/qcom/$(BOARD).dtb"

# Offline assembly consumes this bundle verbatim.
kernel-bundle: kernel-dtb
	+$(KBUILD) Image modules
	@mkdir -- "$(BUNDLE)"
	+$(KBUILD) INSTALL_MOD_PATH="$(abspath $(BUNDLE))/modules" INSTALL_MOD_STRIP=1 modules_install
	@bash tools/export_kernel_bundle.sh "$(KBUILD_OUT)" "$(BUNDLE)" "$${GITHUB_SHA:-$$(git rev-parse HEAD)}" "$(CROSS_COMPILE)gcc"
	@if [[ -n "$(EXTRA_FRAGMENT)" ]]; then \
	  $(PYTHON) tools/verify_kernel_bundle.py --extra-config "$(abspath $(EXTRA_FRAGMENT))" "$(BUNDLE)"; \
	else \
	  $(PYTHON) tools/verify_kernel_bundle.py "$(BUNDLE)"; \
	fi

desktop-profile:
	@$(PYTHON) tools/distro_profile.py validate-desktop "$(DISTRO)" "$(DESKTOP)"
	@$(PYTHON) tools/desktop_profile.py manifest "$(DESKTOP)" "out/desktop-profile.json" --distro "$(DISTRO)"

distro-profile:
	@$(PYTHON) tools/distro_profile.py validate "$(DISTRO)"

boot-image:
	@DISTRO="$(DISTRO)" DESKTOP="$(DESKTOP)" PSYCHE_USERSPACE_COMMIT="$(PSYCHE_USERSPACE_COMMIT)" \
	  PSYCHE_USER_SOURCE_ID="$(PSYCHE_USER_SOURCE_ID)" \
	  bash tools/build_mainline_boot_image.sh "$(BUNDLE)" "$(ASSEMBLY_OUTPUT)"

assembly-preflight:
	@$(PYTHON) tools/distro_profile.py require-buildable "$(DISTRO)"
	@$(PYTHON) tools/distro_profile.py validate-desktop "$(DISTRO)" "$(DESKTOP)"
	@builder="$$($(PYTHON) tools/distro_profile.py property "$(DISTRO)" rootfs_builder)"; \
	  DISTRO="$(DISTRO)" DESKTOP="$(DESKTOP)" bash "$$builder" --preflight
	@bash tools/build_mainline_initramfs.sh --preflight

assemble:
	@$(PYTHON) tools/distro_profile.py require-buildable "$(DISTRO)"
	@DISTRO="$(DISTRO)" DESKTOP="$(DESKTOP)" bash tools/assemble_mainline.sh "$(BUNDLE)" "$(ASSEMBLY_OUTPUT)"

release-verify:
	@test -n "$(MANIFEST)"
	@$(PYTHON) tools/release_manifest.py verify "$(MANIFEST)"$(if $(BUNDLE), --bundle "$(BUNDLE)")
