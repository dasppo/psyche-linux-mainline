# SPDX-License-Identifier: GPL-3.0-only
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from stage_mainline_kernel import PATCHES


class UsbShutdownPatches(unittest.TestCase):
    def test_dwc3_qcom_legacy_adds_shutdown_hook(self):
        name = "0014-usb-dwc3-qcom-legacy-add-shutdown.patch"
        self.assertIn(name, PATCHES)
        patch = (ROOT / "kernel/patches" / name).read_text()
        self.assertIn("+++ b/drivers/usb/dwc3/dwc3-qcom-legacy.c", patch)
        self.assertIn("+\t.shutdown\t= dwc3_qcom_remove,", patch)

    def test_pmic_typec_adds_shutdown_hook(self):
        name = "0015-usb-typec-qcom-pmic-typec-add-shutdown.patch"
        self.assertIn(name, PATCHES)
        patch = (ROOT / "kernel/patches" / name).read_text()
        self.assertIn("+++ b/drivers/usb/typec/tcpm/qcom/qcom_pmic_typec.c", patch)
        self.assertIn("+\t.shutdown = qcom_pmic_typec_remove,", patch)


if __name__ == "__main__":
    unittest.main()
