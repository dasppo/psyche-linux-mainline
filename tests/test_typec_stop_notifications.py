# SPDX-License-Identifier: GPL-3.0-only
"""Check the PMIC VBUS notification lifetime without compiling the driver."""

from pathlib import Path
import re
import unittest


PATCH = (Path(__file__).resolve().parents[1] /
         "kernel/patches/0016-qcom-pmic-typec-stop-notifications.patch").read_text()
SOURCE = "\n".join(line[1:] for line in PATCH.splitlines()
                   if line.startswith((" ", "+")) and not line.startswith("+++"))


def body(name):
    match = re.search(r"^static (?:int|void) " + name +
                      r"\([^;{]*\)\s*\{(.*?)^\}", SOURCE, re.M | re.S)
    if match is None:
        raise AssertionError(f"Missing complete function {name}")
    return match[1]


class TypeCStopNotificationTests(unittest.TestCase):
    def vbus_critical_section(self, source):
        calls = re.findall(r"mutex_(lock|unlock)\(&pmic_typec_port->vbus_lock\);", source)
        self.assertEqual(calls, ["lock", "unlock"])
        match = re.search(r"mutex_lock\(&pmic_typec_port->vbus_lock\);(.*?)"
                          r"mutex_unlock\(&pmic_typec_port->vbus_lock\);", source, re.S)
        self.assertIsNotNone(match)
        return match[1]

    def test_notification_uses_the_bound_port_under_the_vbus_mutex(self):
        source = body("qcom_pmic_typec_port_set_vbus")
        critical = self.vbus_critical_section(source)
        self.assertRegex(critical, r"if \(pmic_typec_port->tcpm_port\)\s*"
                         r"tcpm_vbus_change\(pmic_typec_port->tcpm_port\);")
        self.assertEqual(source.count("tcpm_vbus_change("), 1)

    def test_stop_drains_irqs_before_clearing_the_bound_port_under_the_same_mutex(self):
        source = body("qcom_pmic_typec_port_stop")
        critical = self.vbus_critical_section(source)
        self.assertRegex(critical, r"^\s*pmic_typec_port->tcpm_port = NULL;\s*$")
        self.assertRegex(source,
                         r"for \(i = 0; i < pmic_typec_port->nr_irqs; i\+\+\)\s*"
                         r"disable_irq\(pmic_typec_port->irq_data\[i\]\.irq\);")
        lock = source.index("mutex_lock(")
        self.assertLess(source.index("disable_irq("), lock)
        self.assertLess(source.index("disable_delayed_work_sync("), lock)
        self.assertNotRegex(source[:lock], r"\b(?:if|return)\b")
        self.assertRegex(source, r"mutex_unlock\(&pmic_typec_port->vbus_lock\);\s*$")

    def test_start_publishes_the_port_after_configuration_and_before_enabling_irqs(self):
        source = body("qcom_pmic_typec_port_start")
        critical = self.vbus_critical_section(source)
        self.assertRegex(critical, r"^\s*pmic_typec_port->tcpm_port = tcpm_port;\s*$")
        self.assertLess(source.rindex("goto done;"), source.index("mutex_lock("))
        self.assertLess(source.index("mutex_unlock("), source.index("enable_irq("))
        self.assertRegex(source, r"done:\s*if \(ret\)\s*"
                         r"disable_delayed_work_sync\(&pmic_typec_port->cc_debounce_dwork\);"
                         r"\s*return ret;\s*$")

    def test_vbus_transition_and_error_handling_do_not_require_a_bound_port(self):
        source = body("qcom_pmic_typec_port_set_vbus")
        critical = self.vbus_critical_section(source)
        self.assertRegex(critical,
                         r"^\s*if \(pmic_typec_port->vbus_enabled == on\)\s*goto done;\s*"
                         r"ret = qcom_pmic_typec_port_vbus_toggle\(pmic_typec_port, on\);\s*"
                         r"if \(ret\)\s*goto done;\s*pmic_typec_port->vbus_enabled = on;")
        self.assertEqual(source.count("qcom_pmic_typec_port_vbus_toggle("), 1)
        self.assertRegex(source, r"mutex_unlock\(&pmic_typec_port->vbus_lock\);"
                         r"\s*return ret;\s*$")


if __name__ == "__main__":
    unittest.main()
