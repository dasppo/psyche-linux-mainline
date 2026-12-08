# SPDX-License-Identifier: GPL-3.0-only
"""Run actual patched PM callbacks with synthetic host-side fault injection.

The GPL-2.0 kernel callback text is extracted from the patches at test time;
this original harness is GPL-3.0-only. No kernel tree or hardware is required.
The PM stubs model a held-active UART and helper disable/enable balancing,
not the kernel's scheduler, deferred runtime resume, or physical clocks.
The reviewed serial_core returns zero from both uart_*_port APIs even after
some internal errors. Injected API errors below are defensive contract tests,
not claims that those internal errors are exposed by the current kernel.
"""
import ctypes
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
QCA_PATCH = ROOT / "kernel/patches/0002-hci-qca-runtime-suspend-for-s2idle.patch"
GENI_PATCH = ROOT / "kernel/patches/0004-qcom-geni-gate-nonconsole-clocks-in-suspend.patch"


def patched_source(path):
    return "\n".join(line[1:] for line in path.read_text().splitlines()
                     if line.startswith((" ", "+")) and not line.startswith("+++"))


def function(source, name):
    match = re.search(r"static int (?:__maybe_unused )?" + name + r"\([^;{}]+\)\n\{", source)
    if not match:
        raise AssertionError(f"Missing complete patched function: {name}")
    depth = 1
    for end in range(match.end(), len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return source[match.start():end + 1]
    raise AssertionError(f"Incomplete patched function: {name}")


STUBS = r"""
#include <stdbool.h>
#include <stdint.h>
#include <errno.h>
#include <stdarg.h>
#include <string.h>
#define __maybe_unused
#define fallthrough __attribute__((fallthrough))
#define QCA_SUSPENDING 0
#define QCA_ROM_FW 1
#define QCA_BT_OFF 2
#define QCA_IBS_DISABLED 3
#define QCA_SSR_TRIGGERED 4
#define HCI_IBS_TX_ASLEEP 0
#define HCI_IBS_TX_AWAKE 1
#define HCI_IBS_TX_WAKING 2
#define HCI_IBS_RX_ASLEEP 0
#define HCI_IBS_SLEEP_IND 0xfe
#define HCI_IBS_TX_VOTE_CLOCK_OFF 1
#define CMD_TRANS_TIMEOUT 100
#define IBS_BTSOC_TX_IDLE_TIMEOUT 200
#define IBS_DISABLE_SSR_TIMEOUT 300
#define FW_DOWNLOAD_TIMEOUT 400
#define TASK_UNINTERRUPTIBLE 0
#define SINGLE_DEPTH_NESTING 0
#define QCOM_ICC_TAG_ACTIVE_ONLY 0
#define QCOM_ICC_TAG_ALWAYS 1
typedef uint8_t u8;
struct device { void *data; int id, depth, active, suspend_error, resume_error; };
struct serdev_controller { struct device dev; };
struct serdev_device { struct device dev; struct serdev_controller *ctrl; };
struct hci_uart { void *priv, *hdev; struct serdev_device *serdev; };
struct qca_serdev { struct hci_uart serdev_hu; };
struct qca_data {
    unsigned long flags;
    /* The added state member is inserted verbatim from the actual patch. */
    QCA_PM_MEMBER
    int tx_ibs_state, rx_ibs_state, hci_ibs_lock, suspend_wait_q;
    int ws_awake_device, ws_awake_rx, wake_retrans_timer, tx_idle_timer;
    int ibs_sent_slps;
};
struct uart_port { void *private_data; int console, suspended; };
struct qcom_geni_private_data { void *drv; };
struct qcom_geni_serial_port { struct uart_port uport; int se; };
static struct qca_data qca;
static struct qca_serdev qcadev;
static struct serdev_controller controller;
static struct serdev_device serdev;
static struct qcom_geni_private_data private_data;
static struct qcom_geni_serial_port port;
static struct device host;
static int events[512], count, bad_access, underflow, errors, reported;
static int uart_suspend_error, uart_resume_error, write_error, wait_result, fw_ready;
static void event(int id) { events[count++] = id; }
static void *dev_get_drvdata(struct device *dev) { return dev->data; }
static struct serdev_device *to_serdev_device(struct device *dev) { return (void *)dev; }
static void *serdev_device_get_drvdata(struct serdev_device *dev) { return dev->dev.data; }
static void set_bit(int bit, unsigned long *flags) { *flags |= 1UL << bit; }
static void clear_bit(int bit, unsigned long *flags) { *flags &= ~(1UL << bit); }
static bool test_bit(int bit, unsigned long *flags) { return !!(*flags & (1UL << bit)); }
#define spin_lock_irqsave_nested(lock, flags, nesting) do { (flags) = 0; } while (0)
#define spin_unlock_irqrestore(lock, flags) do { (void)(flags); } while (0)
#define BT_ERR(...) do {} while (0)
#define bt_dev_err(...) do {} while (0)
static void cancel_work_sync(int *work) { event(10); }
static void timer_delete(int *timer) { event(11); }
static void serdev_device_write_flush(struct serdev_device *dev) { event(12); }
static int serdev_device_write_buf(struct serdev_device *dev, u8 *cmd, int length)
{
    event(13);
    if (!host.active || length != 1 || *cmd != HCI_IBS_SLEEP_IND) bad_access++;
    return write_error ? write_error : length;
}
static void serdev_device_wait_until_sent(struct serdev_device *dev, int timeout)
{ event(14); if (timeout != CMD_TRANS_TIMEOUT) bad_access++; }
static void serial_clock_vote(int vote, struct hci_uart *hu)
{ event(15); if (vote != HCI_IBS_TX_VOTE_CLOCK_OFF) bad_access++; }
static int wait_rx(int queue, bool asleep, int timeout)
{ event(16); if (timeout != IBS_BTSOC_TX_IDLE_TIMEOUT) bad_access++; return wait_result; }
#define wait_event_interruptible_timeout(queue, cond, timeout) wait_rx(queue, cond, timeout)
static int wait_on_bit_timeout(unsigned long *flags, int bit, int state, unsigned long timeout)
{
    event(17);
    if (timeout != FW_DOWNLOAD_TIMEOUT && timeout != IBS_DISABLE_SSR_TIMEOUT) bad_access++;
    if (fw_ready) clear_bit(bit, flags);
    return fw_ready ? 0 : -EAGAIN;
}
static int pm_runtime_force_suspend(struct device *dev)
{
    event(dev->id * 10 + 1);
    dev->depth++;
    if (dev->suspend_error) {
        /* The real helper re-enables runtime PM on its own error path. */
        dev->depth--;
        return dev->suspend_error;
    }
    dev->active = 0;
    return 0;
}
static int pm_runtime_force_resume(struct device *dev)
{
    event(dev->id * 10 + 2);
    if (!dev->depth) underflow++;
    dev->depth--;
    /* The real helper re-enables PM even when runtime_resume fails. */
    if (dev->resume_error) return dev->resume_error;
    dev->active = 1;
    return 0;
}
static bool uart_console(struct uart_port *uport) { return uport->console; }
static int uart_suspend_port(void *drv, struct uart_port *uport)
{
    event(40);
    if (!host.active) bad_access++;
    if (uart_suspend_error) return uart_suspend_error;
    uport->suspended = 1;
    return 0;
}
static int uart_resume_port(void *drv, struct uart_port *uport)
{
    event(41);
    if (!host.active) bad_access++;
    if (uart_resume_error) return uart_resume_error;
    uport->suspended = 0;
    return 0;
}
static void geni_icc_set_tag(int *se, int tag) { *se = tag; event(50 + tag); }
static int geni_icc_set_bw(int *se) { event(52); return 0; }
static void dev_err(struct device *dev, const char *format, ...)
{
    va_list args;
    va_start(args, format);
    reported = va_arg(args, int);
    va_end(args);
    errors++;
    event(60);
}
"""
HARNESS = r"""
void reset(int console)
{
    memset(&qca, 0, sizeof(qca));
    memset(&qcadev, 0, sizeof(qcadev));
    memset(&controller, 0, sizeof(controller));
    memset(&serdev, 0, sizeof(serdev));
    memset(&port, 0, sizeof(port));
    memset(&host, 0, sizeof(host));
    controller.dev.id = 2;
    controller.dev.active = host.active = 1;
    host.id = 3;
    host.data = &port;
    port.uport.private_data = &private_data;
    port.uport.console = console;
    port.se = QCOM_ICC_TAG_ALWAYS;
    serdev.ctrl = &controller;
    serdev.dev.data = &qcadev;
    qcadev.serdev_hu.priv = &qca;
    qcadev.serdev_hu.serdev = &serdev;
    count = bad_access = underflow = errors = reported = 0;
    uart_suspend_error = uart_resume_error = write_error = fw_ready = 0;
    wait_result = 1;
}
void configure_qca(int flags, int tx_state) { qca.flags = flags; qca.tx_ibs_state = tx_state; }
void fault(int which, int error)
{
    switch (which) {
    case 0: controller.dev.suspend_error = error; break;
    case 1: controller.dev.resume_error = error; break;
    case 2: host.suspend_error = error; break;
    case 3: host.resume_error = error; break;
    case 4: uart_suspend_error = error; break;
    case 5: uart_resume_error = error; break;
    case 6: write_error = error; break;
    case 7: wait_result = error; break;
    case 8: fw_ready = error; break;
    }
}
int run(int which)
{
    switch (which) {
    case 0: return qca_suspend(&serdev.dev);
    case 1: return qca_resume(&serdev.dev);
    case 2: return qcom_geni_serial_suspend(&host);
    case 3: return qcom_geni_serial_resume(&host);
    default: return -EINVAL;
    }
}
int state(int which)
{
    switch (which) {
    case 0: return test_bit(QCA_SUSPENDING, &qca.flags);
    case 1: return controller.dev.depth;
    case 2: return host.depth;
    case 3: return controller.dev.active;
    case 4: return host.active;
    case 5: return port.uport.suspended;
    case 6: return qca.serdev_pm_suspended;
    case 7: return bad_access;
    case 8: return errors;
    case 9: return reported;
    case 10: return count;
    case 11: return qca.tx_ibs_state;
    case 12: return qca.ibs_sent_slps;
    case 13: return port.se;
    case 14: return underflow;
    default: return -1;
    }
}
int event_at(int i) { return events[i]; }
void clear_events(void) { count = 0; }
"""


class UartPmTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc")
        if compiler is None:
            raise RuntimeError("A host C compiler is required for the UART PM tests")
        qca = patched_source(QCA_PATCH)
        geni = patched_source(GENI_PATCH)
        member = re.search(r"^\s*bool serdev_pm_suspended;[^\n]*", qca, re.M)
        if not member:
            raise AssertionError("Missing actual QCA PM pairing field")
        source = STUBS.replace("QCA_PM_MEMBER", member[0])
        source += "\n" + "\n".join(function(qca, name) for name in ("qca_suspend", "qca_resume"))
        source += "\n" + "\n".join(function(geni, name) for name in ("qcom_geni_serial_suspend", "qcom_geni_serial_resume"))
        source += HARNESS
        cls.temporary = tempfile.TemporaryDirectory(prefix="uart-pm-test-")
        cls.addClassCleanup(cls.temporary.cleanup)
        directory = Path(cls.temporary.name)
        c_file = directory / "callbacks.c"
        so_file = directory / "callbacks.so"
        c_file.write_text(source)
        subprocess.run([compiler, "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                        "-Wno-unused-parameter", "-shared", "-fPIC", str(c_file),
                        "-o", str(so_file)], check=True, capture_output=True, text=True)
        cls.lib = ctypes.CDLL(str(so_file))
        for name, args, result in (("reset", 1, None), ("configure_qca", 2, None),
                                   ("fault", 2, None), ("run", 1, ctypes.c_int),
                                   ("state", 1, ctypes.c_int), ("event_at", 1, ctypes.c_int),
                                   ("clear_events", 0, None)):
            method = getattr(cls.lib, name)
            method.argtypes = [ctypes.c_int] * args
            method.restype = result

    def setUp(self):
        self.lib.reset(0)

    def tearDown(self):
        self.assertEqual(self.lib.state(7), 0, "UART access while resources are off")
        self.assertEqual(self.lib.state(14), 0, "unpaired runtime-PM enable")

    def events(self):
        return [self.lib.event_at(i) for i in range(self.lib.state(10))]

    def assert_balanced(self):
        self.assertEqual([self.lib.state(i) for i in (0, 1, 2, 5, 6)], [0] * 5)

    def test_child_parent_order_and_repeated_full_cycles(self):
        for _ in range(4):
            self.lib.clear_events()
            for callback in (0, 2, 3, 1):
                self.assertEqual(self.lib.run(callback), 0)
            self.assertEqual(self.events(), [10, 10, 16, 21, 40, 31, 32, 41, 22])
            self.assert_balanced()

    def test_qca_tx_drains_before_force_suspend(self):
        self.lib.configure_qca(0, 2)
        self.assertEqual(self.lib.run(0), 0)
        self.assertEqual(self.events(), [10, 10, 11, 11, 12, 13, 14, 15, 16, 21])
        self.assertEqual(self.lib.state(11), 0)
        self.assertEqual(self.lib.state(12), 1)
        self.assertEqual(self.lib.run(1), 0)
        self.assert_balanced()

    def test_qca_early_returns_do_not_enable_unpaired_pm(self):
        for flags in (1 << 1, 1 << 2):
            for _ in range(3):
                self.lib.configure_qca(flags, 0)
                self.assertEqual(self.lib.run(0), 0)
                self.assertEqual(self.lib.run(1), 0)
                self.assertEqual(self.events(), [])
                self.assert_balanced()

    def test_qca_fw_and_ssr_timeout_or_completion(self):
        for flags in (1 << 3, (1 << 3) | (1 << 4)):
            with self.subTest(flags=flags):
                self.lib.reset(0)
                self.lib.configure_qca(flags, 0)
                self.assertEqual(self.lib.run(0), -110)
                self.assertEqual(self.events(), [17])
                self.assert_balanced()
                self.lib.fault(8, 1)
                self.assertEqual(self.lib.run(0), 0)
                self.assertEqual(self.lib.run(1), 0)
                self.assert_balanced()

    def test_qca_pre_pm_failures_propagate_without_force(self):
        for tx, fault, value, expected in ((1, 6, -5, -5), (9, 7, 1, -22),
                                           (0, 7, 0, -110), (0, 7, -4, -4)):
            with self.subTest(tx=tx, fault=fault, value=value):
                self.lib.reset(0)
                self.lib.configure_qca(0, tx)
                self.lib.fault(fault, value)
                self.assertEqual(self.lib.run(0), expected)
                self.assertNotIn(21, self.events())
                self.assert_balanced()

    def test_qca_force_suspend_error_unwinds_flag_and_retries_next_cycle(self):
        self.lib.fault(0, -5)
        self.assertEqual(self.lib.run(0), -5)
        self.assert_balanced()
        self.assertNotIn(22, self.events())
        self.lib.fault(0, 0)
        self.assertEqual(self.lib.run(0), 0)
        self.assertEqual(self.lib.run(1), 0)
        self.assert_balanced()

    def test_qca_force_resume_error_keeps_suspending_but_consumes_pair(self):
        self.assertEqual(self.lib.run(0), 0)
        self.lib.fault(1, -5)
        self.assertEqual(self.lib.run(1), -5)
        self.assertEqual([self.lib.state(i) for i in (0, 1, 3, 6)], [1, 0, 0, 0])
        # Resume failure already consumed the helper's disable reference.
        # A fresh suspend/resume cycle must acquire a new pair.
        self.lib.fault(1, 0)
        self.assertEqual(self.lib.run(0), 0)
        self.assertEqual(self.lib.run(1), 0)
        self.assert_balanced()

    def test_geni_uart_suspend_error_stops_before_force(self):
        self.lib.fault(4, -16)
        self.assertEqual(self.lib.run(2), -16)
        self.assertEqual(self.events(), [40])
        self.assert_balanced()

    def test_geni_force_suspend_error_restores_uart_locally(self):
        for _ in range(3):
            self.lib.clear_events()
            self.lib.fault(2, -5)
            self.assertEqual(self.lib.run(2), -5)
            self.assertEqual(self.events(), [40, 31, 41])
            self.assert_balanced()
            self.assertEqual(self.lib.state(4), 1)
        self.lib.fault(2, 0)
        self.assertEqual(self.lib.run(2), 0)
        self.assertEqual(self.lib.run(3), 0)
        self.assert_balanced()

    def test_geni_rollback_error_is_reported_without_losing_primary_error(self):
        self.lib.fault(2, -5)
        self.lib.fault(5, -16)
        self.assertEqual(self.lib.run(2), -5)
        self.assertEqual(self.events(), [40, 31, 41, 60])
        self.assertEqual([self.lib.state(i) for i in (2, 4, 5, 8, 9)], [0, 1, 1, 1, -16])

    def test_geni_force_resume_error_prevents_uart_access(self):
        self.assertEqual(self.lib.run(2), 0)
        self.lib.fault(3, -5)
        self.lib.clear_events()
        self.assertEqual(self.lib.run(3), -5)
        self.assertEqual(self.events(), [32])
        self.assertEqual([self.lib.state(i) for i in (2, 4, 5)], [0, 0, 1])

    def test_geni_uart_resume_error_is_returned_without_re_disabling_pm(self):
        self.assertEqual(self.lib.run(2), 0)
        self.lib.fault(5, -16)
        self.lib.clear_events()
        self.assertEqual(self.lib.run(3), -16)
        self.assertEqual(self.events(), [32, 41])
        self.assertEqual([self.lib.state(i) for i in (2, 4, 5)], [0, 1, 1])

    def test_console_success_keeps_existing_icc_sequence(self):
        self.lib.reset(1)
        self.assertEqual(self.lib.run(2), 0)
        self.assertEqual(self.lib.run(3), 0)
        self.assertEqual(self.events(), [50, 52, 40, 41, 51, 52])
        self.assert_balanced()

    def test_console_uart_suspend_failure_restores_icc_tag(self):
        self.lib.reset(1)
        self.lib.fault(4, -16)
        self.assertEqual(self.lib.run(2), -16)
        self.assertEqual(self.events(), [50, 52, 40, 51, 52])
        self.assertEqual(self.lib.state(13), 1)
        self.assert_balanced()

    def test_parent_suspend_failure_unwinds_already_suspended_child(self):
        self.assertEqual(self.lib.run(0), 0)
        self.lib.fault(2, -5)
        self.assertEqual(self.lib.run(2), -5)
        # PM core resumes successful children; the failed parent rolled itself back.
        self.assertEqual(self.lib.run(1), 0)
        self.assertEqual(self.events(), [10, 10, 16, 21, 40, 31, 41, 22])
        self.assert_balanced()


if __name__ == "__main__":
    unittest.main()
