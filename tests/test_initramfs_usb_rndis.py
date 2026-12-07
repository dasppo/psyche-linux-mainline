# SPDX-License-Identifier: GPL-3.0-only
"""The rescue helper runs setup_usb_rndis a second time after a normal attempt.

Real configfs lives under /sys, so these tests run the function from the init
with its three sysfs paths redirected into a temporary tree. A kernel-created
"usb0" net device and the function's ifname attribute are created by hand,
because configfs creates them without userspace help.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
INIT = (ROOT / "kernel/initramfs/init").read_text()
START = "setup_usb_rndis() {"
END = "\n}\n\nrescue_shell() {"
FUNCTION = START + INIT.split(START, 1)[1].split(END, 1)[0] + "\n}\n"
SHELLS = ["/bin/sh"]
if Path("/bin/bash").exists():
    SHELLS.append("/bin/bash")


class UsbRndisSetup(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.udc = self.root / "udc"
        self.net = self.root / "net"
        self.config = self.root / "config"
        for directory in (self.udc, self.net, self.config):
            directory.mkdir()
        (self.udc / "a600000.dwc3").write_text("")

    def gadget(self):
        return self.config / "psyche"

    def make_function(self):
        function = self.gadget() / "functions/rndis.usb0"
        function.mkdir(parents=True, exist_ok=True)
        (function / "ifname").write_text("usb0\n")

    def run_setup(self, calls=1):
        script = self.root / "setup.sh"
        body = (FUNCTION
                .replace("/sys/class/udc/", f"{self.udc}/")
                .replace("/sys/class/net/", f"{self.net}/")
                .replace("/sys/kernel/config/usb_gadget/psyche", str(self.gadget())))
        lines = ["sleep() { :; }", body]
        for index in range(calls):
            lines.append(f"setup_usb_rndis")
            lines.append(f"printf 'rc{index}=%s\\n' \"$?\"")
        lines.append('printf \'cwd=%s\\n\' "$PWD"')
        script.write_text("\n".join(lines) + "\n")
        results = {}
        for shell in SHELLS:
            result = subprocess.run([shell, str(script)], cwd=self.root, capture_output=True,
                                    text=True, timeout=30, env={**os.environ})
            results[shell] = result
        return results

    def assert_all(self, results, check):
        for shell, result in results.items():
            with self.subTest(shell=shell):
                check(result)

    def test_fresh_setup_creates_the_link_and_binds_the_udc(self):
        self.make_function()
        results = self.run_setup()
        self.assert_all(results, lambda result: self.assertEqual(result.returncode, 0, result.stderr))
        self.assertTrue((self.gadget() / "configs/c.1/rndis.usb0").is_symlink())
        self.assertEqual((self.gadget() / "UDC").read_text().strip(), "a600000.dwc3")
        self.assert_all(results, lambda result: self.assertIn("rc0=0", result.stdout))

    def test_retry_after_a_partial_setup_binds_without_creating_the_link_again(self):
        # The link already exists but the UDC was never bound, as happens when
        # the first attempt failed after linking the function into the config.
        self.make_function()
        configs = self.gadget() / "configs/c.1"
        configs.mkdir(parents=True, exist_ok=True)
        (configs / "rndis.usb0").symlink_to("../../functions/rndis.usb0")
        (self.gadget() / "UDC").write_text("")
        results = self.run_setup()
        self.assert_all(results, lambda result: self.assertIn("rc0=0", result.stdout))
        self.assertEqual((self.gadget() / "UDC").read_text().strip(), "a600000.dwc3")

    def test_udc_holding_an_empty_string_is_bound_instead_of_being_skipped(self):
        # configfs reports PAGE_SIZE from stat for text attributes, so an
        # unbound UDC that was written with "" looks non-empty to `test -s`
        # even though its content still says that no controller is bound.
        self.make_function()
        (self.gadget() / "UDC").write_text("\n")
        results = self.run_setup()
        self.assert_all(results, lambda result: self.assertIn("rc0=0", result.stdout))
        self.assertEqual((self.gadget() / "UDC").read_text().strip(), "a600000.dwc3")

    def test_repeated_successful_calls_stay_successful(self):
        self.make_function()
        results = self.run_setup(calls=2)
        self.assert_all(results, lambda result: self.assertIn("rc0=0", result.stdout))
        self.assert_all(results, lambda result: self.assertIn("rc1=0", result.stdout))

    def test_interface_of_another_name_is_not_reused(self):
        # Another gadget can create rndis0 with the same MAC prefix; accepting
        # any usb*/rndis* name skipped this gadget and left the boot without
        # USB networking.
        self.make_function()
        (self.gadget() / "functions/rndis.usb0/dev_addr").write_text("02:12:42:00:00:01\n")
        netdev = self.net / "rndis0"
        netdev.mkdir()
        (netdev / "address").write_text("02:12:42:00:00:01\n")
        results = self.run_setup()
        self.assert_all(results, lambda result: self.assertIn("rc0=0", result.stdout))
        self.assertTrue((self.gadget() / "configs/c.1/rndis.usb0").is_symlink())
        self.assertEqual((self.gadget() / "UDC").read_text().strip(), "a600000.dwc3")

    def test_interface_with_another_mac_is_not_reused(self):
        self.make_function()
        (self.gadget() / "functions/rndis.usb0/dev_addr").write_text("02:12:42:00:00:01\n")
        netdev = self.net / "usb0"
        netdev.mkdir()
        (netdev / "address").write_text("02:12:42:00:00:99\n")
        results = self.run_setup()
        self.assert_all(results, lambda result: self.assertIn("rc0=0", result.stdout))
        self.assertTrue((self.gadget() / "configs/c.1/rndis.usb0").is_symlink())
        self.assertEqual((self.gadget() / "UDC").read_text().strip(), "a600000.dwc3")

    def test_interface_of_this_gadget_is_reused(self):
        self.make_function()
        (self.gadget() / "functions/rndis.usb0/dev_addr").write_text("02:12:42:00:00:01\n")
        (self.gadget() / "UDC").write_text("a600000.dwc3\n")
        netdev = self.net / "usb0"
        netdev.mkdir()
        (netdev / "address").write_text("02:12:42:00:00:01\n")
        results = self.run_setup()
        self.assert_all(results, lambda result: self.assertIn("rc0=0", result.stdout))
        self.assertFalse((self.gadget() / "idVendor").exists())
        self.assertFalse(os.path.lexists(self.gadget() / "configs/c.1/rndis.usb0"))

    def test_reused_interface_is_bound_before_the_setup_reports_success(self):
        # A bind that failed after registering the net device leaves usb0 and a
        # matching dev_addr behind while the UDC is still empty; reusing that
        # interface without binding it left the rescue shell without USB.
        self.make_function()
        (self.gadget() / "functions/rndis.usb0/dev_addr").write_text("02:12:42:00:00:01\n")
        (self.gadget() / "UDC").write_text("")
        netdev = self.net / "usb0"
        netdev.mkdir()
        (netdev / "address").write_text("02:12:42:00:00:01\n")
        results = self.run_setup()
        self.assert_all(results, lambda result: self.assertIn("rc0=0", result.stdout))
        self.assertEqual((self.gadget() / "UDC").read_text().strip(), "a600000.dwc3")
        self.assertFalse((self.gadget() / "idVendor").exists())

    def test_failure_does_not_leave_the_shell_in_the_gadget_directory(self):
        self.make_function()
        (self.gadget() / "functions/rndis.usb0/dev_addr").mkdir()
        results = self.run_setup()
        self.assert_all(results, lambda result: self.assertIn("rc0=1", result.stdout))
        self.assert_all(results, lambda result: self.assertIn(f"cwd={self.root}", result.stdout))


if __name__ == "__main__":
    unittest.main()
