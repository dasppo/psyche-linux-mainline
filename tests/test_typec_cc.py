# SPDX-License-Identifier: GPL-3.0-only
"""Check the PMIC Type-C CC patch's register contract without compiling C."""

from pathlib import Path
import re
import unittest


PATCH = (Path(__file__).resolve().parents[1] /
         "kernel/patches/0012-qcom-pmic-typec-set-cc.patch").read_text()
AFTER = "\n".join(line[1:] for line in PATCH.splitlines()
                  if line.startswith((" ", "+")) and not line.startswith("+++"))
FUNCTION = re.search(r"static int qcom_pmic_typec_port_set_cc\(.*?\n\}", AFTER, re.S)
if FUNCTION is None:
    raise AssertionError("The CC regression check needs the complete patched function")
SOURCE = FUNCTION.group()


class TypeCCCContractTests(unittest.TestCase):
    def test_open_rd_and_all_rp_values_select_their_terminations(self):
        switch = re.search(r"switch \(cc\) \{(.*?)\n\t\}", SOURCE, re.S)
        self.assertIsNotNone(switch)
        initial_mode = re.findall(r"\bmode\s*=\s*(\w+);", SOURCE[:switch.start()])
        self.assertEqual(initial_mode, ["EN_SRC_ONLY"])
        cases = re.findall(r"case (TYPEC_CC_\w+):(.*?)(?=\n\t(?:case |default:))",
                           switch[1], re.S)
        selections = {}
        for cc, statements in cases:
            mode = re.findall(r"\bmode\s*=\s*(\w+);", statements)
            current = re.findall(r"\bcurrsrc\s*=\s*(\w+);", statements)
            self.assertEqual(len(current), 1)
            selections[cc] = (mode[-1] if mode else initial_mode[0], current[0])
        self.assertEqual(selections, {
            "TYPEC_CC_OPEN": ("TYPEC_DISABLE_CMD", "TYPEC_SRC_RP_SEL_80UA"),
            "TYPEC_CC_RD": ("EN_SNK_ONLY", "TYPEC_SRC_RP_SEL_80UA"),
            "TYPEC_CC_RP_DEF": ("EN_SRC_ONLY", "TYPEC_SRC_RP_SEL_80UA"),
            "TYPEC_CC_RP_1_5": ("EN_SRC_ONLY", "TYPEC_SRC_RP_SEL_180UA"),
            "TYPEC_CC_RP_3_0": ("EN_SRC_ONLY", "TYPEC_SRC_RP_SEL_330UA"),
        })
        self.assertRegex(switch[1], r"default:\s*dev_warn\([^;]*\);\s*"
                         r"ret = -EINVAL;\s*goto done;")

    def test_current_source_is_written_only_for_rp(self):
        source_mode = re.search(r"if \(mode == EN_SRC_ONLY\) \{(.*?)\n\t\}", SOURCE, re.S)
        self.assertIsNotNone(source_mode)
        self.assertRegex(source_mode[1], r"ret = regmap_write\(pmic_typec_port->regmap,\s*"
                         r"pmic_typec_port->base \+ TYPEC_CURRSRC_CFG_REG,\s*currsrc\);")
        self.assertEqual(SOURCE.count("TYPEC_CURRSRC_CFG_REG"), 1)

    def test_mode_write_clears_try_mode_and_precedes_publishing_cc(self):
        mode_write = re.search(r"ret = regmap_update_bits\(pmic_typec_port->regmap,\s*"
                               r"pmic_typec_port->base \+ TYPEC_MODE_CFG_REG,\s*"
                               r"TYPEC_POWER_ROLE_CMD_MASK \| TYPEC_TRY_MODE_MASK,\s*mode\);",
                               SOURCE)
        self.assertIsNotNone(mode_write)
        prefix = SOURCE[:mode_write.start()]
        self.assertEqual(prefix.count("{") - prefix.count("}"), 1,
                         "All valid pulls must reach the mode write")
        self.assertLess(SOURCE.index("TYPEC_CURRSRC_CFG_REG"), mode_write.start())
        self.assertLess(mode_write.end(), SOURCE.index("pmic_typec_port->cc = cc;"))
        self.assertLess(SOURCE.index("pmic_typec_port->cc = cc;"),
                        SOURCE.index("qcom_pmic_set_cc_debounce(pmic_typec_port);"))

    def test_every_register_error_exits_before_success_state(self):
        calls = list(re.finditer(r"ret = regmap_(?:read|write|update_bits)\([^;]*\);", SOURCE))
        self.assertEqual(len(calls), 3)
        lock = SOURCE.index("spin_lock_irqsave(")
        publish = SOURCE.index("pmic_typec_port->cc = cc;")
        for call in calls:
            with self.subTest(operation=call[0].split("(", 1)[0]):
                self.assertGreater(call.start(), lock)
                self.assertLess(call.end(), publish)
                self.assertRegex(SOURCE[call.end():], r"^\s*if \(ret\)\s*goto done;")
        self.assertRegex(SOURCE[publish:], r"cc = cc;\s*"
                         r"qcom_pmic_set_cc_debounce\(pmic_typec_port\);\s*ret = 0;\s*"
                         r"done:\s*spin_unlock_irqrestore\(&pmic_typec_port->lock, flags\);")

    def test_error_diagnostics_do_not_read_uninitialized_values(self):
        self.assertRegex(SOURCE, r"spin_unlock_irqrestore\(&pmic_typec_port->lock, flags\);"
                         r"\s*if \(ret\)\s*return ret;\s*dev_dbg\(")
        self.assertIn("mode 0x%x", SOURCE)
        self.assertRegex(SOURCE, r"\n\s*return ret;\s*\}$")


if __name__ == "__main__":
    unittest.main()
