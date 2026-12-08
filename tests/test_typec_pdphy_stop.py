# SPDX-License-Identifier: GPL-3.0-only
"""Execute the patched PD PHY shutdown with register and regulator faults."""
import ctypes
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / "kernel/patches/0021-usb-typec-qcom-pmic-disable-pdphy-on-stop.patch"


def patched_function(name):
    source = "\n".join(line[1:] for line in PATCH.read_text().splitlines()
                       if line.startswith((" ", "+")) and not line.startswith("+++"))
    match = re.search(r"static (?:int|void) " + name + r"\([^;{}]+\)\n\{", source)
    if not match:
        raise AssertionError(f"Missing complete patched function {name}")
    depth = 1
    for end in range(match.end(), len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return source[match.start():end + 1]
    raise AssertionError(f"Unclosed function {name}")


STUBS = r"""
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#define USB_PDPHY_EN_CONTROL_REG 0x46
struct irq_data { int irq; };
struct pmic_typec_pdphy {
    void *dev, *regmap, *vdd_pdphy;
    unsigned int base;
    int nr_irqs, reset_work;
    struct irq_data irq_data[8];
};
struct pmic_typec { struct pmic_typec_pdphy *pmic_typec_pdphy; };
static int events[32], count, write_error, power_error;
static int phy_enabled, frame_filter, powered, errors, bad_access, register_address;
static int reported[4];
static void event(int value) { events[count++] = value; }
static void disable_irq(int irq) { event(irq); }
static void cancel_work_sync(int *work)
{
    (void)work;
    /* A queued reset restores the frame filter before draining completes. */
    frame_filter = 1;
    event(20);
}
static void qcom_pmic_typec_pdphy_reset_on(struct pmic_typec_pdphy *phy)
{
    (void)phy;
    if (!powered) bad_access++;
    frame_filter = 0;
    event(30);
}
static int regmap_write(void *regmap, unsigned int address, unsigned int value)
{
    (void)regmap;
    if (!powered || value != 0) bad_access++;
    register_address = address;
    event(40);
    if (write_error) return write_error;
    phy_enabled = value;
    return 0;
}
static int regulator_disable(void *regulator)
{
    (void)regulator;
    event(50);
    if (power_error) return power_error;
    powered = 0;
    return 0;
}
static void dev_err(void *dev, const char *format, ...)
{
    va_list args;
    (void)dev;
    va_start(args, format);
    reported[errors++] = va_arg(args, int);
    va_end(args);
}
"""
HARNESS = r"""
void run_stop(int irqs, int reg_error, int regulator_error)
{
    struct pmic_typec_pdphy phy = {.base = 0x2000, .nr_irqs = irqs};
    struct pmic_typec tcpm = {.pmic_typec_pdphy = &phy};
    int i;
    count = errors = bad_access = register_address = 0;
    write_error = reg_error;
    power_error = regulator_error;
    phy_enabled = frame_filter = powered = 1;
    for (i = 0; i < irqs; i++) phy.irq_data[i].irq = 10 + i;
    qcom_pmic_typec_pdphy_stop(&tcpm);
}
int get_state(int which)
{
    switch (which) {
    case 0: return phy_enabled;
    case 1: return powered;
    case 2: return errors;
    case 3: return bad_access;
    case 4: return register_address;
    case 5: return count;
    case 6: return frame_filter;
    default: return -1;
    }
}
int get_event(int index) { return events[index]; }
int get_error(int index) { return reported[index]; }
"""


class PdphyStopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc")
        if not compiler:
            raise RuntimeError("A host C compiler is required for PD PHY fault tests")
        cls.temporary = tempfile.TemporaryDirectory(prefix="pdphy-stop-test-")
        cls.addClassCleanup(cls.temporary.cleanup)
        source = Path(cls.temporary.name) / "test.c"
        source.write_text(STUBS + patched_function("qcom_pmic_typec_pdphy_disable")
                          + "\n" + patched_function("qcom_pmic_typec_pdphy_stop") + HARNESS)
        library = source.with_suffix(".so")
        subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-shared",
                        "-fPIC", str(source), "-o", str(library)], check=True,
                       capture_output=True, text=True)
        cls.lib = ctypes.CDLL(str(library))
        cls.lib.run_stop.argtypes = [ctypes.c_int] * 3
        cls.lib.run_stop.restype = None
        for name in ("get_state", "get_event", "get_error"):
            method = getattr(cls.lib, name)
            method.argtypes = [ctypes.c_int]
            method.restype = ctypes.c_int

    def run_stop(self, irqs=3, register_error=0, regulator_error=0):
        self.lib.run_stop(irqs, register_error, regulator_error)
        self.assertEqual(self.lib.get_state(3), 0, "register access after power removal")
        events = [self.lib.get_event(i) for i in range(self.lib.get_state(5))]
        self.assertEqual(events, list(range(10, 10 + irqs)) + [20, 30, 40, 50])
        self.assertEqual(self.lib.get_state(4), 0x2046)
        self.assertEqual(self.lib.get_state(6), 0, "frame filter restored after reset")
        return [self.lib.get_error(i) for i in range(self.lib.get_state(2))]

    def test_all_irqs_drain_before_disable_and_supply_removal(self):
        self.assertEqual(self.run_stop(), [])
        self.assertEqual(self.lib.get_state(0), 0)
        self.assertEqual(self.lib.get_state(1), 0)

    def test_zero_and_multiple_irq_cleanup(self):
        for count in (0, 1, 8):
            with self.subTest(count=count):
                self.assertEqual(self.run_stop(irqs=count), [])
                self.assertEqual(self.lib.get_state(0), 0)

    def test_register_error_is_reported_and_supply_cleanup_continues(self):
        self.assertEqual(self.run_stop(register_error=-5), [-5])
        self.assertEqual(self.lib.get_state(0), 1)
        self.assertEqual(self.lib.get_state(1), 0)

    def test_supply_error_is_reported_after_hardware_disable(self):
        self.assertEqual(self.run_stop(regulator_error=-16), [-16])
        self.assertEqual(self.lib.get_state(0), 0)
        self.assertEqual(self.lib.get_state(1), 1)

    def test_both_cleanup_errors_are_reported(self):
        self.assertEqual(self.run_stop(register_error=-5, regulator_error=-16), [-5, -16])


if __name__ == "__main__":
    unittest.main()
