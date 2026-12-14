#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Apply the Xiaomi 12X board support to a pinned Linux source tree."""
import argparse
import filecmp
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
KERNEL = ROOT / "kernel"
BOARD = "sm8250-xiaomi-psyche"
PATCHES = (
    "0001-asoc-qcom-sm8250-add-tertiary-tdm.patch",
    "0002-hci-qca-runtime-suspend-for-s2idle.patch",
    "0003-pcie-qcom-psyche-suspend.patch",
    "0004-qcom-geni-gate-nonconsole-clocks-in-suspend.patch",
    "0005-ov13b10-add-of-match.patch",
    "0006-camss-cphy-sm8250.patch",
    "0007-pcie-qcom-sm8250-no-l0s.patch",
    "0008-mhi-use-qcom-sdx55-profile.patch",
    "0009-mhi-diagnostic-tracing.patch",
    "0010-mhi-refined-startup-diagnostics.patch",
    "0011-drm-msm-dsi-stabilize-link-clocks.patch",
    "0012-qcom-pmic-typec-set-cc.patch",
    "0013-qcom-pmic-typec-drain-work.patch",
    "0014-usb-dwc3-qcom-legacy-add-shutdown.patch",
    "0015-usb-typec-qcom-pmic-typec-add-shutdown.patch",
    "0016-qcom-pmic-typec-stop-notifications.patch",
    "0017-camss-sm8250-shared-clock-rates.patch",
    "0018-drm-msm-mdss-release-init-pins.patch",
    "0019-clk-qcom-dispcc-release-init-pins.patch",
    "0020-drm-msm-dsi-report-frame-transfer.patch",
    "0021-usb-typec-qcom-pmic-disable-pdphy-on-stop.patch",
    "0022-soc-qcom-smp2p-preserve-state-unless-restarted.patch",
    "0023-media-i2c-ak7375-unwind-failed-resume.patch",
    "0024-mhi-report-selected-ee-transition.patch",
    "0025-mhi-sample-startup-control-head.patch",
)


def sync_file(source, dest):
    """Copy source over dest, refusing to follow a symlink out of the tree."""
    if dest.is_symlink():
        raise ValueError(f"refusing to stage through the symlink {dest}")
    if not dest.is_file() or not filecmp.cmp(source, dest, shallow=False):
        shutil.copy2(source, dest)


def ensure_line(path, line):
    original = path.read_text()
    if line not in original.splitlines():
        path.write_text(original.rstrip() + "\n" + line + "\n")


def stage_driver(directory, local, target, symbol, title, dependencies, end_marker):
    sync_file(KERNEL / "drivers" / local, directory / f"{target}.c")
    config = directory / "Kconfig"
    original = config.read_text()
    name = f"config {symbol}"
    if name not in original.splitlines():
        position = original.rfind(end_marker)
        if position < 0:
            raise ValueError(f"Cannot locate {symbol} section in {config}")
        deps = "\n".join(f"\t{line}" for line in dependencies)
        config.write_text(original[:position] + f'\n{name}\n\ttristate "{title}"\n{deps}\n\n' + original[position:])
    ensure_line(directory / "Makefile", f"obj-$(CONFIG_{symbol}) += {target}.o")


def patch_paths(path):
    """Read the paths of unified text patches using the same -p1 stripping."""
    paths = set()
    headers = re.findall(r"^--- (.+)\n\+\+\+ (.+)\n(?=@@ )", path.read_text(), re.MULTILINE)
    for pair in headers:
        for header in pair:
            name = header.split("\t", 1)[0]
            if name == "/dev/null":
                continue
            relative = Path(name.partition("/")[2])
            if not relative.parts or relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"Invalid patch path in {path.name}: {name}")
            paths.add(relative)
    if not paths:
        raise ValueError(f"No unified text patch paths in {path.name}")
    return paths


def apply_patch(src, name, reverse=False):
    args = ["patch", "-d", str(src), "-p1", "--fuzz=0", "--force",
            "--reverse" if reverse else "--forward",
            "--no-backup-if-mismatch", "--reject-file=-",
            "-i", str(KERNEL / "patches" / name)]
    subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def apply_patch_stack(src):
    """Validate a pristine tree or applied prefix and roll back failed syncs."""
    src = src.resolve()
    paths = sorted(set().union(*(patch_paths(KERNEL / "patches" / name) for name in PATCHES)))
    with tempfile.TemporaryDirectory(prefix="kernel-patch-stack-") as temporary:
        original = Path(temporary) / "original"
        original.mkdir()
        for relative in paths:
            source = src / relative
            if source.resolve() != source or (source.exists() and not source.is_file()):
                raise ValueError(f"Expected a regular patch target: {relative}")
            dest = original / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            if source.is_file():
                shutil.copy2(source, dest)

        scratch = Path(temporary) / "replay"
        # Later patches can replace earlier context. Undo each candidate prefix
        # in reverse order, then require the entire stack to replay without fuzz.
        for prefix in range(len(PATCHES), -1, -1):
            shutil.copytree(original, scratch)
            try:
                for name in reversed(PATCHES[:prefix]):
                    apply_patch(scratch, name, reverse=True)
                for name in PATCHES:
                    apply_patch(scratch, name)
            except subprocess.CalledProcessError as error:
                failure = error
                shutil.rmtree(scratch)
                continue

            attempted = []
            try:
                for relative in paths:
                    source = scratch / relative
                    dest = src / relative
                    if source.is_file():
                        if dest.is_file() and filecmp.cmp(source, dest, shallow=False):
                            continue
                        attempted.append(relative)
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        sync_file(source, dest)
                    elif dest.is_file():
                        attempted.append(relative)
                        dest.unlink()
            except OSError as error:
                rollback_errors = []
                for relative in reversed(attempted):
                    source = original / relative
                    dest = src / relative
                    try:
                        if source.is_file():
                            shutil.copy2(source, dest)
                        elif dest.is_file():
                            dest.unlink()
                    except OSError as rollback_error:
                        rollback_errors.append(f"{relative}: {rollback_error}")
                if rollback_errors:
                    raise OSError("Patch sync failed and rollback was incomplete\n"
                                  + "\n".join(rollback_errors)) from error
                raise
            return
    raise ValueError("Source does not match a pristine tree or an applied patch prefix\n"
                     + failure.stdout.strip()) from failure


def stage_board_dts(qcom, pcie2_msi):
    if pcie2_msi not in ("dw", "mbi"):
        raise ValueError("Unknown PCIe2 MSI controller")
    name = f"{BOARD}.dts"
    target = qcom / name
    if target.is_symlink() or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1)):
        raise ValueError(f"Expected a regular device tree target: {target}")
    source = (KERNEL / "dts" / name).read_text()
    if pcie2_msi == "mbi":
        anchor = "/dts-v1/;\n"
        if source.count(anchor) != 1 or "#ifdef PSYCHE_PCIE2_MBI" not in source:
            raise ValueError("Expected the PCIe2 MSI selection in the board source")
        source = source.replace(anchor, anchor + "\n#define PSYCHE_PCIE2_MBI 1\n")
    # A restored default must be newer than the previous variant's DTB.
    if not target.exists() or target.read_text() != source:
        target.write_text(source)


def stage(src, pcie2_msi="dw"):
    qcom = src / "arch/arm64/boot/dts/qcom"
    if any(path.stem != BOARD for path in qcom.glob(f"{BOARD}-*.dts")):
        raise ValueError("Use a pinned Linux source tree without other board variants")

    apply_patch_stack(src)
    binding = src / "Documentation/devicetree/bindings/arm/qcom.yaml"
    replace_once(binding, "              - xiaomi,pipa\n          - const: qcom,sm8250\n",
                 "              - xiaomi,pipa\n              - xiaomi,psyche\n          - const: qcom,sm8250\n")
    stage_driver(src / "drivers/gpu/drm/panel", "panel-xiaomi-psyche-csot-l3a.c",
                 "panel-xiaomi-psyche-csot-l3a", "DRM_PANEL_XIAOMI_PSYCHE_CSOT_L3A", "Xiaomi 12X CSOT L3A DSC panel",
                 ("depends on OF && DRM_MIPI_DSI && BACKLIGHT_CLASS_DEVICE", "select DRM_DISPLAY_DSC_HELPER"), "endmenu\n")
    stage_driver(src / "drivers/input/touchscreen", "touchscreen-st-fts5-spi.c", "touchscreen-st-fts5-spi",
                 "TOUCHSCREEN_ST_FTS5_SPI", "STMicroelectronics FTS5 SPI touchscreen (Xiaomi 12X)",
                 ("depends on SPI && OF",), "endif\n")
    stage_driver(src / "drivers/power/supply", "charger-qcom-pm8150b.c", "qcom_pm8150b_charger",
                 "CHARGER_QCOM_PM8150B", "Qualcomm PM8150B SMB5 charger",
                 ("depends on MFD_SPMI_PMIC || COMPILE_TEST", "depends on IIO", "select REGMAP_SPMI"),
                 "endif # POWER_SUPPLY\n")
    # A single DSC slice on a single DSI link needs just one DSC encoder.
    replace_once(src / "drivers/gpu/drm/msm/disp/dpu1/dpu_encoder.c",
                 "\t\tif (topology->num_intf >= 2 || dpu_kms->catalog->dsc_count >= 2)\n",
                 "\t\tif (topology->num_intf >= 2 ||\n"
                 "\t\t    (dsc->slice_count > 1 && dpu_kms->catalog->dsc_count >= 2))\n")
    stage_driver(src / "drivers/input/misc", "haptics-aw8697.c", "aw8697", "INPUT_AW8697",
                 "Awinic AW8697 Haptic Driver Support", ("depends on I2C && INPUT", "select INPUT_FF_MEMLESS",
                  "select REGMAP_I2C"), "endif\n")
    binding = src / "Documentation/devicetree/bindings/input/awinic,aw86927.yaml"
    if binding.is_file():
        text = binding.read_text()
        if "- const: awinic,aw8697\n" not in text:
            anchor = "      - const: awinic,aw86927\n"
            if anchor in text:
                binding.write_text(text.replace(anchor, anchor + "      - const: awinic,aw8697\n", 1))

    for sensor, title in (("imx766", "Sony IMX766"), ("ov32b40", "OmniVision OV32B40"),
                          ("s5k5e9", "Samsung S5K5E9")):
        stage_driver(src / "drivers/media/i2c", f"media-i2c/{sensor}.c", sensor, f"VIDEO_{sensor.upper()}",
                     f"{title} sensor support", ("depends on I2C && VIDEO_DEV", "select V4L2_FWNODE"),
                     '\nendif\n\nmenu "Flash devices"')

    stage_board_dts(qcom, pcie2_msi)
    ensure_line(qcom / "Makefile", f"dtb-$(CONFIG_ARCH_QCOM) += {BOARD}.dtb")
    print("[PASS] Xiaomi 12X board support staged")


def replace_once(path, before, after):
    original = path.read_text()
    if after in original:
        return
    if original.count(before) != 1:
        raise ValueError(f"Expected one source anchor in {path}")
    path.write_text(original.replace(before, after, 1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--pcie2-msi", choices=("dw", "mbi"), default="dw")
    args = parser.parse_args()
    try:
        stage(args.source.resolve(), args.pcie2_msi)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"[FAIL] {error}\n")
