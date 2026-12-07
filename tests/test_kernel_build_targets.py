# SPDX-License-Identifier: GPL-3.0-only
import os
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from check_kernel_config import settings
from verify_kernel_bundle import check_module_abi, vermagic


class ModuleAbi(unittest.TestCase):
    """The stamped ABI must be derived, not just the release string."""

    BOARD = {"CONFIG_SMP": "y", "CONFIG_PREEMPT_BUILD": "y", "CONFIG_MODULE_UNLOAD": "y"}

    def test_board_configuration_reproduces_the_installed_abi(self):
        self.assertEqual(vermagic(self.BOARD, "7.2.0-psyche"),
                         "7.2.0-psyche SMP preempt mod_unload aarch64")

    def test_preempt_flavour_follows_the_configuration(self):
        cases = (
            ({"CONFIG_PREEMPT_RT": "y", "CONFIG_PREEMPT_BUILD": "y"}, "preempt_rt"),
            ({"CONFIG_PREEMPT_BUILD": "y"}, "preempt"),
            ({"CONFIG_PREEMPT": "y"}, None),
        )
        for extra, flavour in cases:
            with self.subTest(flavour=flavour):
                config = {"CONFIG_SMP": "y", "CONFIG_MODULE_UNLOAD": "y"} | extra
                abi = vermagic(config, "7.2.0-psyche")
                self.assertIn("SMP", abi)
                if flavour:
                    self.assertIn(f" {flavour} ", abi)
                for other in {"preempt", "preempt_rt"} - {flavour}:
                    self.assertNotIn(f" {other} ", abi)

    def test_optional_tokens_follow_the_configuration(self):
        self.assertIn("modversions", vermagic({"CONFIG_MODVERSIONS": "y"}, "7.2.0-psyche"))
        self.assertNotIn("SMP", vermagic({}, "7.2.0-psyche"))
        self.assertNotIn("mod_unload", vermagic({"CONFIG_MODULE_UNLOAD": "n"}, "7.2.0-psyche"))
        self.assertTrue(vermagic({}, "7.2.0-psyche").endswith(" aarch64"))

    def test_module_with_a_different_preemption_is_rejected(self):
        expected = vermagic(self.BOARD, "7.2.0-psyche")
        check_module_abi("fs/f2fs/f2fs.ko", expected, expected)
        for foreign in ("7.2.0-psyche SMP aarch64",
                        "7.2.0-psyche SMP preempt mod_unload modversions aarch64",
                        "7.2.0-psyche SMP preempt_rt mod_unload aarch64",
                        "6.11.0-psyche SMP preempt mod_unload aarch64"):
            with self.subTest(foreign=foreign):
                with self.assertRaisesRegex(ValueError, "Module ABI mismatch"):
                    check_module_abi("fs/f2fs/f2fs.ko", foreign, expected)

    def test_bundle_audit_compares_the_whole_abi_string(self):
        script = (ROOT / "tools/verify_kernel_bundle.py").read_text()
        self.assertIn("check_module_abi(name, magic, expected_abi)", script)
        self.assertIn("expected_abi = vermagic(config, release)", script)
        self.assertNotRegex(script, r"magic\[0\] == release")

    def test_board_fragment_keeps_unloadable_modules_and_no_rt(self):
        config = settings(ROOT / "kernel/configs/psyche.fragment")
        self.assertEqual(config["CONFIG_MODULE_UNLOAD"], "y")
        self.assertNotEqual(config.get("CONFIG_PREEMPT_RT"), "y")
        # SMP and the preemption flavour come from the arm64 defconfig base, so
        # the fragment is combined with the settings the installed bundle uses.
        board = config | {"CONFIG_SMP": "y", "CONFIG_PREEMPT_BUILD": "y"}
        self.assertEqual(vermagic(board, "7.2.0-psyche"),
                         "7.2.0-psyche SMP preempt mod_unload aarch64")


class KernelBuildTargets(unittest.TestCase):
    def dry_run(self, target):
        environment = os.environ.copy()
        environment.pop("MAKEFLAGS", None)
        environment.pop("MFLAGS", None)
        return subprocess.check_output(
            ["make", "--dry-run", target, "MAKE=echo"],
            cwd=ROOT, env=environment, text=True, stderr=subprocess.STDOUT,
        )

    def test_dtb_target_does_not_build_the_kernel_or_modules(self):
        commands = self.dry_run("kernel-dtb")
        self.assertIn("qcom/sm8250-xiaomi-psyche.dtb", commands)
        self.assertIn("tools/audit_mainline_dtb.py", commands)
        self.assertNotIn(" Image modules", commands)
        self.assertNotIn(" modules_install", commands)
        self.assertNotIn("tools/export_kernel_bundle.sh", commands)

    def test_bundle_keeps_the_full_build_and_export(self):
        commands = self.dry_run("kernel-bundle")
        self.assertIn("qcom/sm8250-xiaomi-psyche.dtb", commands)
        self.assertIn(" Image modules", commands)
        self.assertIn(" modules_install", commands)
        self.assertIn("tools/export_kernel_bundle.sh", commands)


if __name__ == "__main__":
    unittest.main()
