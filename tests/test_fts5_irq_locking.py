# SPDX-License-Identifier: GPL-3.0-only
"""Check FTS5's specific mutex/IRQ contract without compiling the driver."""

from pathlib import Path
import re
from threading import Lock
import unittest


SOURCE = (Path(__file__).resolve().parents[1] /
          "kernel/drivers/touchscreen-st-fts5-spi.c").read_text()


def body(name):
    source = re.sub(r"/\*.*?\*/|//[^\n]*", "", SOURCE, flags=re.S)
    match = re.search(r"\b" + name + r"\s*\([^;{}]*\)\s*\{", source)
    if match is None:
        raise AssertionError(f"Missing function {name}")
    start, depth = match.end(), 1
    for end in range(start, len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return source[start:end]
    raise AssertionError(f"Unclosed function {name}")


class FTS5IRQLockingTests(unittest.TestCase):
    def test_irq_and_power_transitions_share_the_mutex(self):
        for entry, transition in (("panel_unpreparing", "power_down"),
                                  ("suspend", "power_down"),
                                  ("power_down_action", "power_down"),
                                  ("panel_prepared", "power_up_and_init"),
                                  ("resume", "power_up_and_init"),
                                  ("spi_probe", "power_up_and_init")):
            with self.subTest(entry=entry):
                calls = re.findall(r"\b(mutex_lock|mutex_unlock|st_fts5_power_\w+)\(([^()]*)\)",
                                   body("st_fts5_" + entry))
                self.assertEqual(calls, [("mutex_lock", "&ts->lock"),
                                        ("st_fts5_" + transition, "ts"),
                                        ("mutex_unlock", "&ts->lock")])
        self.assertRegex(body("st_fts5_irq_thread"),
                         r"mutex_lock\(&ts->lock\);\s*if \(!ts->powered\)\s*\{\s*"
                         r"mutex_unlock\(&ts->lock\);\s*return IRQ_HANDLED;\s*\}\s*"
                         r"ret = st_fts5_spi_write_read")

    def test_pending_irq_and_immediate_resume(self):
        match = re.search(r"else\s+(disable_irq(?:_nosync)?)\(ts->irq\);",
                          body("st_fts5_set_irq"))
        self.assertIsNotNone(match, "Review the changed IRQ-disable branch")
        for resume in (False, True):
            with self.subTest(resume=resume):
                mutex, powered, reads = Lock(), True, []

                def irq():
                    if not mutex.acquire(blocking=False):
                        return False
                    try:
                        if powered:
                            reads.append("SPI")
                        return True
                    finally:
                        mutex.release()

                def disable_irq():
                    self.assertTrue(irq(), "Deadlock: IRQ waits for the held ts->lock")

                with mutex:
                    self.assertFalse(irq())
                    {"disable_irq": disable_irq, "disable_irq_nosync": lambda: None}[match[1]]()
                    powered = False
                if resume:
                    with mutex:
                        powered = True
                self.assertTrue(irq())
                self.assertEqual(reads, ["SPI"] if resume else [])

    def test_powered_and_irq_state_order(self):
        down, up = body("st_fts5_power_down"), body("st_fts5_power_up_and_init")
        self.assertLess(down.index("st_fts5_set_irq(ts, false)"), down.index("regulator_disable"))
        self.assertLess(down.rindex("regulator_disable"), down.index("ts->powered = false"))
        self.assertLess(up.index("st_fts5_enable_scan"), up.index("ts->powered = true"))
        self.assertLess(up.index("ts->powered = true"), up.index("st_fts5_set_irq(ts, true)"))
        self.assertRegex(body("st_fts5_set_irq"), r"if \(enable == ts->irq_enabled\)\s*return;")
        self.assertEqual(len(re.findall(r"\bst_fts5_set_irq\s*\(", SOURCE)), 3)
        for helper in ("st_fts5_power_down", "st_fts5_power_up_and_init"):
            self.assertEqual(len(re.findall(r"\b" + helper + r"\s*\(", SOURCE)), 4)

    def test_managed_teardown_order(self):
        probe = body("st_fts5_spi_probe")
        irq = probe.index("devm_request_threaded_irq")
        for resource in ("ts = devm_kzalloc", "ts->tx_buf = devm_kzalloc",
                         "ts->rx_buf = devm_kzalloc", "devm_input_allocate_device",
                         "input_register_device"):
            self.assertLess(probe.index(resource), irq)  # devres releases in reverse order.
        for cleanup in ("devm_drm_panel_add_follower", "devm_add_action_or_reset"):
            self.assertGreater(probe.index(cleanup), irq)
        self.assertIn("IRQF_ONESHOT | IRQF_NO_AUTOEN", probe)
        self.assertNotRegex(SOURCE, r"\.(?:remove|shutdown)\s*=")  # New hooks need a lifetime review.


if __name__ == "__main__":
    unittest.main()
