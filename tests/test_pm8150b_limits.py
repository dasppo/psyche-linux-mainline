# SPDX-License-Identifier: GPL-3.0-only
"""Compile the driver's actual current-limit paths with host register stubs."""

import ctypes
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "kernel/drivers/charger-qcom-pm8150b.c"


def function(source, name):
    match = re.search(r"^static (?:inline )?(?:int|void|irqreturn_t)\s+" +
                      re.escape(name) + r"\s*\([^;{}]*\)\s*\{", source, re.M)
    if match is None:
        raise AssertionError(f"Missing function {name}")
    depth = 1
    for end in range(match.end(), len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return source[match.start():end + 1]
    raise AssertionError(f"Unclosed function {name}")


def extracted_source():
    source = re.sub(r"/\*.*?\*/|//[^\n]*", "", DRIVER.read_text(), flags=re.S)
    names = ("SDP_CURRENT_UA", "CDP_CURRENT_UA", "DCP_CURRENT_UA",
             "PSYCHE_MAX_USBIN_UA", "CURRENT_SCALE_FACTOR",
             "USBIN_CURRENT_LIMIT_CFG", "USBIN_CURRENT_LIMIT_MASK",
             "CMD_APSD", "APSD_RERUN_BIT")
    constants = []
    for name in names:
        match = re.search(r"^#define\s+" + name + r"\s+[^\n]+", source, re.M)
        if match is None:
            raise AssertionError(f"Missing constant {name}")
        constants.append(match[0])
    probe = function(source, "smb5_probe")
    initializers = []
    for member in ("user_current_limit_ua", "charger_current_limit_ua"):
        matches = re.findall(r"chip->" + member + r"\s*=\s*[^;]+;", probe)
        if len(matches) != 1:
            raise AssertionError(f"Expected one probe initializer for {member}")
        initializers.append(matches[0])
    helpers = [function(source, name) for name in (
        "smb5_get_input_current_limit", "smb5_write_current_limit",
        "smb5_set_current_limit", "smb5_status_change_work",
        "smb5_handle_usb_plugin")]
    return "\n".join(constants), "\n".join(initializers), "\n".join(helpers)


STUBS = r"""
#include <assert.h>
#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
typedef uint8_t u8;
typedef int irqreturn_t;
#define BIT(n) (1U << (n))
#define GENMASK(h, l) ((~0U >> (31 - (h))) & (~0U << (l)))
#define min(a, b) ((a) < (b) ? (a) : (b))
#define min_t(t, a, b) min((t)(a), (t)(b))
#define container_of(p, t, m) ((t *)((char *)(p) - offsetof(t, m)))
#define IRQ_HANDLED 1
#define msecs_to_jiffies(x) (x)
#define msleep(x) ((void)(x))
#define dev_err(...) (++errors)
enum { POWER_SUPPLY_USB_TYPE_UNKNOWN, POWER_SUPPLY_USB_TYPE_SDP,
       POWER_SUPPLY_USB_TYPE_CDP, POWER_SUPPLY_USB_TYPE_DCP };
struct mutex { int held; };
struct work_struct { int unused; };
struct delayed_work { struct work_struct work; };
struct regmap { unsigned int raw; };
struct smb5_chip {
    unsigned int base;
    struct regmap *regmap;
    struct mutex current_limit_lock;
    unsigned int user_current_limit_ua, charger_current_limit_ua;
    struct delayed_work status_change_work;
    void *dev, *chg_psy;
};
static struct smb5_chip device;
static struct regmap registers;
static int errors, writes, reads, fail_writes, fail_reads, bad_reads;
static int online, detected_type, notifications;
static void mutex_lock(struct mutex *lock) { assert(!lock->held); lock->held = 1; }
static void mutex_unlock(struct mutex *lock) { assert(lock->held); lock->held = 0; }
static int regmap_write(struct regmap *map, unsigned int reg, unsigned int value)
{
    assert(device.current_limit_lock.held);
    assert(reg == device.base + USBIN_CURRENT_LIMIT_CFG);
    ++writes;
    if (fail_writes) { --fail_writes; return -EIO; }
    map->raw = value;
    return 0;
}
static int regmap_read(struct regmap *map, unsigned int reg, unsigned int *value)
{
    assert(reg == device.base + USBIN_CURRENT_LIMIT_CFG);
    ++reads;
    if (fail_reads) { --fail_reads; return -EIO; }
    *value = map->raw;
    if (bad_reads) { --bad_reads; ++*value; }
    return 0;
}
static int regmap_update_bits(struct regmap *map, unsigned int reg,
                              unsigned int mask, unsigned int value)
{
    (void)map; (void)reg; (void)mask; (void)value;
    return 0;
}
static int smb5_get_prop_usb_online(struct smb5_chip *chip, int *value)
{ (void)chip; *value = online; return 0; }
static int smb5_apsd_get_charger_type(struct smb5_chip *chip, unsigned int *value)
{ (void)chip; *value = detected_type; return 0; }
static void power_supply_changed(void *supply)
{ (void)supply; ++notifications; }
static void schedule_delayed_work(struct delayed_work *work, unsigned int delay)
{ (void)work; (void)delay; }
"""

WRAPPERS = r"""
int reset(void)
{
    struct smb5_chip *chip = &device;
    memset(chip, 0, sizeof(*chip));
    chip->regmap = &registers;
    chip->base = 0x1000;
    /* Probe assignments are inserted directly from the driver here. */
    @INITIALIZERS@
    errors = writes = reads = fail_writes = fail_reads = bad_reads = 0;
    notifications = 0;
    online = 1;
    detected_type = POWER_SUPPLY_USB_TYPE_SDP;
    mutex_lock(&chip->current_limit_lock);
    int rc = smb5_write_current_limit(chip);
    mutex_unlock(&chip->current_limit_lock);
    return rc;
}
int set_limit(int value) { return smb5_set_current_limit(&device, value); }
void detect(int type)
{
    detected_type = type;
    smb5_status_change_work(&device.status_change_work.work);
    assert(!device.current_limit_lock.held);
}
void plug(void) { smb5_handle_usb_plugin(0, &device); }
void set_online(int value) { online = value; }
void faults(int write_count, int read_count, int mismatch_count)
{ fail_writes = write_count; fail_reads = read_count; bad_reads = mismatch_count; }
int user_limit(void) { return device.user_current_limit_ua; }
int source_limit(void) { return device.charger_current_limit_ua; }
int applied_limit(void)
{
    int value = -1;
    assert(!smb5_get_input_current_limit(&device, &value));
    return value;
}
int write_count(void) { return writes; }
int error_count(void) { return errors; }
"""


class PM8150BLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc")
        if compiler is None:
            raise unittest.SkipTest("host C compiler unavailable")
        temporary = tempfile.TemporaryDirectory(prefix="pm8150b-limits-")
        cls.addClassCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        constants, initializers, helpers = extracted_source()
        source = directory / "limits.c"
        source.write_text(constants + "\n" + STUBS + "\n" + helpers + "\n" +
                          WRAPPERS.replace("@INITIALIZERS@", initializers))
        library = directory / "limits.so"
        result = subprocess.run(
            [compiler, "-std=gnu11", "-Wall", "-Wextra", "-Werror",
             "-Wno-unused-parameter", "-shared", "-fPIC", str(source), "-o", str(library)],
            text=True, capture_output=True, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        cls.lib = ctypes.CDLL(str(library))
        for name, arguments in {"reset": 0, "set_limit": 1, "detect": 1,
                                "plug": 0, "set_online": 1, "faults": 3,
                                "user_limit": 0, "source_limit": 0,
                                "applied_limit": 0, "write_count": 0,
                                "error_count": 0}.items():
            getattr(cls.lib, name).argtypes = [ctypes.c_int] * arguments
        for name in ("detect", "plug", "set_online", "faults"):
            getattr(cls.lib, name).restype = None

    def setUp(self):
        self.assertEqual(self.lib.reset(), 0)

    def assert_limits(self, user, source, applied):
        self.assertEqual(self.lib.user_limit(), user)
        self.assertEqual(self.lib.source_limit(), source)
        self.assertEqual(self.lib.applied_limit(), applied)

    def test_probe_default_survives_all_detected_sources_without_userspace(self):
        self.assert_limits(500000, 500000, 500000)
        for usb_type, source in ((2, 1500000), (3, 1500000), (1, 500000), (0, 500000)):
            with self.subTest(usb_type=usb_type):
                self.lib.detect(usb_type)
                self.assert_limits(500000, source, 500000)

    def test_reprobe_resets_an_explicitly_raised_user_limit(self):
        self.assertEqual(self.lib.set_limit(3000000), 0)
        self.lib.detect(3)
        self.assert_limits(3000000, 1500000, 1500000)
        self.assertEqual(self.lib.reset(), 0)
        self.lib.detect(3)
        self.assert_limits(500000, 1500000, 500000)

    def test_low_user_limits_survive_detection_and_plugin(self):
        for requested in (0, 250000, 500000):
            with self.subTest(requested=requested):
                self.assertEqual(self.lib.set_limit(requested), 0)
                self.lib.detect(3)
                self.assert_limits(requested, 1500000, requested)
                self.lib.plug()
                self.assert_limits(requested, 500000, requested)
                self.lib.detect(2)
                self.assert_limits(requested, 1500000, requested)

    def test_offline_work_keeps_source_and_user_limits(self):
        self.lib.detect(3)
        self.lib.set_online(0)
        before = self.lib.write_count()
        self.lib.detect(0)
        self.assertEqual(self.lib.write_count(), before)
        self.assert_limits(500000, 1500000, 500000)
        self.lib.plug()
        self.assert_limits(500000, 500000, 500000)

    def test_setter_still_accepts_higher_ceiling_and_obeys_source(self):
        self.assertEqual(self.lib.set_limit(3000000), 0)
        self.assert_limits(3000000, 500000, 500000)
        self.lib.detect(3)
        self.assert_limits(3000000, 1500000, 1500000)

    def test_requests_round_down_to_register_steps(self):
        self.lib.detect(3)
        for requested, applied in ((1, 0), (49999, 0), (50001, 50000),
                                   (249999, 200000), (549999, 500000),
                                   (1499999, 1450000)):
            with self.subTest(requested=requested):
                self.assertEqual(self.lib.set_limit(requested), 0)
                self.assert_limits(requested, 1500000, applied)

    def test_invalid_requests_do_not_touch_state_or_register(self):
        for requested in (-1, 3000001, 2147483647):
            before = self.lib.write_count()
            self.assertEqual(self.lib.set_limit(requested), -22)
            self.assertEqual(self.lib.write_count(), before)
            self.assert_limits(500000, 500000, 500000)

    def test_failed_raise_restores_previous_lower_user_ceiling(self):
        for fault in ((1, 0, 0), (0, 1, 0), (0, 0, 1)):
            with self.subTest(fault=fault):
                self.lib.reset()
                self.lib.detect(3)
                self.lib.faults(*fault)
                before = self.lib.write_count()
                self.assertEqual(self.lib.set_limit(1000000), -5)
                self.assertEqual(self.lib.write_count(), before + 2)
                self.assert_limits(500000, 1500000, 500000)

    def test_failed_lower_request_is_retained_and_restored(self):
        for fault in ((1, 0, 0), (0, 1, 0), (0, 0, 1)):
            with self.subTest(fault=fault):
                self.lib.reset()
                self.lib.detect(3)
                self.lib.faults(*fault)
                self.assertEqual(self.lib.set_limit(249999), -5)
                self.assert_limits(249999, 1500000, 200000)
                self.lib.plug()
                self.assert_limits(249999, 500000, 200000)

    def test_restore_failure_logs_and_retains_lower_ceiling_for_retry(self):
        self.lib.detect(3)
        self.lib.faults(2, 0, 0)
        self.assertEqual(self.lib.set_limit(250000), -5)
        self.assertEqual(self.lib.error_count(), 1)
        self.assert_limits(250000, 1500000, 500000)
        self.lib.detect(3)
        self.assert_limits(250000, 1500000, 250000)


if __name__ == "__main__":
    unittest.main()
