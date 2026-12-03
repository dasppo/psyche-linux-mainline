# SPDX-License-Identifier: GPL-3.0-only
import os
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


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
