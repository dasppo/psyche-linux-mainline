# SPDX-License-Identifier: GPL-3.0-only
"""Check PMIC Type-C work lifetime ordering without compiling the driver."""

from pathlib import Path
import re
import unittest


PATCH = (Path(__file__).resolve().parents[1] /
         "kernel/patches/0013-qcom-pmic-typec-drain-work.patch").read_text()
SOURCE = {
    match[1]: "\n".join(line[1:] for line in match[2].splitlines()
                          if line.startswith((" ", "+")))
    for match in re.finditer(
        r"^@@[^\n]*@@ static (?:int|void) (\w+)\([^\n]*\n"
        r"(.*?)(?=^@@|^diff --git|\Z)", PATCH, re.M | re.S)
}


def body(name):
    if name not in SOURCE:
        raise AssertionError(f"Missing cleanup hunk for {name}")
    return SOURCE[name]


class TypeCCleanupTests(unittest.TestCase):
    def test_pd_reset_work_drains_after_irqs_and_before_power_down(self):
        stop = body("qcom_pmic_typec_pdphy_stop")
        self.assertRegex(stop,
                         r"for \(i = 0; i < pmic_typec_pdphy->nr_irqs; i\+\+\)\s*"
                         r"disable_irq\(pmic_typec_pdphy->irq_data\[i\]\.irq\);\s*"
                         r"cancel_work_sync\(&pmic_typec_pdphy->reset_work\);\s*"
                         r"qcom_pmic_typec_pdphy_reset_on\(pmic_typec_pdphy\);\s*"
                         r"regulator_disable\(pmic_typec_pdphy->vdd_pdphy\);")

    def test_port_stop_disables_requeue_before_tcpm_worker_destruction(self):
        stop = body("qcom_pmic_typec_port_stop")
        self.assertRegex(stop,
                         r"for \(i = 0; i < pmic_typec_port->nr_irqs; i\+\+\)\s*"
                         r"disable_irq\(pmic_typec_port->irq_data\[i\]\.irq\);\s*"
                         r"disable_delayed_work_sync\(&pmic_typec_port->cc_debounce_dwork\);"
                         r"\s*\}")

    def test_start_failure_drains_work_without_disabling_unstarted_irqs(self):
        start = body("qcom_pmic_typec_port_start")
        self.assertRegex(start,
                         r"done:\s*if \(ret\)\s*"
                         r"disable_delayed_work_sync\(&pmic_typec_port->cc_debounce_dwork\);"
                         r"\s*return ret;\s*\}")
        self.assertNotRegex(start, r"\b(?:disable_irq|qcom_pmic_typec_port_stop)\s*\(")
        self.assertEqual(start.count("disable_delayed_work_sync("), 1)

if __name__ == "__main__":
    unittest.main()
