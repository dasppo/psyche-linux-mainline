#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Apply the Xiaomi 12X board support to a pinned Linux source tree."""
import argparse
import filecmp
import shutil
import subprocess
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
)


def sync_file(source, dest):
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


def apply_patch(src, name):
    args = ["patch", "-d", str(src), "-p1", "--fuzz=0", "--no-backup-if-mismatch",
            "-i", str(KERNEL / "patches" / name)]
    if subprocess.run(args + ["--reverse", "--force", "--dry-run", "--silent"],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        subprocess.run(args + ["--forward", "--batch", "--dry-run"], check=True)
        subprocess.run(args + ["--forward", "--batch"], check=True)


def stage(src):
    qcom = src / "arch/arm64/boot/dts/qcom"
    if any(path.stem != BOARD for path in qcom.glob(f"{BOARD}-*.dts")):
        raise ValueError("Use a pinned Linux source tree without other board variants")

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

    for name in PATCHES:
        apply_patch(src, name)
    sync_file(KERNEL / "dts" / f"{BOARD}.dts", qcom / f"{BOARD}.dts")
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
    args = parser.parse_args()
    try:
        stage(args.source.resolve())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"[FAIL] {error}\n")
