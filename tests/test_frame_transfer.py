# SPDX-License-Identifier: GPL-3.0-only
"""Validate frame-transfer notification contracts without hardware or C builds.

The executable model checks the protocol, not the execution of kernel C.
Source-binding assertions catch changes to its critical C gates and ordering.
An explicit --kernel-source additionally validates every patch hunk in memory;
no source checkout is modified and no workspace-specific path is assumed.
"""

import argparse
from dataclasses import dataclass
from itertools import permutations, product
from pathlib import Path
import re
import sys
from threading import Event, Lock, Thread
import unittest


ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / "kernel/patches/0020-drm-msm-dsi-report-frame-transfer.patch"
KERNEL_SOURCE = None


def patch_files():
    files, current, hunk = {}, None, None
    for line in PATCH.read_text().splitlines(keepends=True):
        if line.startswith("diff --git "):
            current = line.split()[3][2:]
            if current.startswith("/") or ".." in Path(current).parts:
                raise AssertionError("Non-relative patch target")
            files[current] = []
            hunk = None
        elif line.startswith("@@ "):
            match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if not match:
                raise AssertionError("Malformed unified hunk")
            values = tuple(int(x) if x is not None else 1 for x in match.groups())
            hunk = [values, [], []]
            files[current].append(hunk)
        elif hunk is not None and line[:1] in (" ", "+", "-"):
            if line[0] != "+":
                hunk[1].append(line[1:])
            if line[0] != "-":
                hunk[2].append(line[1:])
    for hunks in files.values():
        for (_, old_count, _, new_count), old, new in hunks:
            if len(old) != old_count or len(new) != new_count:
                raise AssertionError("Unified hunk line counts disagree")
    return files


def view(name):
    hunks = patch_files()[name]
    if KERNEL_SOURCE is None:
        return "\n".join("".join(new) for _, _, new in hunks)
    original = (KERNEL_SOURCE / name).read_text().splitlines(keepends=True)
    result, cursor = [], 0
    for (start, _, _, _), old, new in hunks:
        start -= 1
        if start < cursor or original[start:start + len(old)] != old:
            raise AssertionError(f"Patch preimage differs: {name}:{start + 1}")
        result.extend(original[cursor:start])
        result.extend(new)
        cursor = start + len(old)
    result.extend(original[cursor:])
    return "".join(result)


def function(source, name):
    source = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)
    match = re.search(r"\b" + name + r"\s*\([^;{}]*\)\s*\{", source)
    if match is None:
        raise AssertionError(f"Missing function {name}")
    start, depth = match.end(), 1
    for end in range(start, len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return source[start:end]
    raise AssertionError(f"Unclosed function {name}")


def condition(expression, values):
    for name, value in sorted(values.items(), key=lambda pair: -len(pair[0])):
        expression = expression.replace(name, str(int(value)))
    expression = expression.replace("&&", " and ").replace("||", " or ")
    expression = re.sub(r"!(?!=)", " not ", expression)
    if re.search(r"\b(?!and\b|or\b|not\b)[A-Za-z_]\w*", expression):
        raise AssertionError(f"Unresolved C condition: {expression}")
    return bool(eval(" ".join(expression.split()), {"__builtins__": {}}, {}))


@dataclass(frozen=True)
class Token:
    serial: int = 0
    epoch: int = 0
    sequence: int = 0


class Host:
    def __init__(self):
        self.lock = Lock()
        self.serial = self.sequence = 0
        self.subscription = self.pending = None
        self.failed = self.poisoned = self.raw_error = False
        self.events = []
        self.callback = None

    def register(self, epoch):
        with self.lock:
            if not epoch:
                return -22
            if self.subscription:
                return -16
            self.failed = False
            self.serial += 1
            self.subscription = (self.serial, epoch)
            return 0

    def unregister(self, epoch):
        with self.lock:
            if self.subscription and self.subscription[1] == epoch:
                self.subscription = self.pending = None
                self.serial += 1

    def begin(self):
        with self.lock:
            if not self.subscription:
                return Token()
            if self.pending:
                self._end(self.pending, -75)
            self.sequence += 1
            self.pending = Token(*self.subscription, self.sequence)
            return self.pending

    def _end(self, token, status):
        if token != self.pending or not self.subscription:
            return
        if (token.serial, token.epoch) != self.subscription:
            return
        self.pending = None
        if status and status != -125:
            self.failed = self.poisoned = True
        self.events.append((token.epoch, token.sequence, status))
        if self.callback:
            self.callback()

    def error(self):
        with self.lock:
            if self.subscription and self.pending:
                self._end(self.pending, -5)
            self.raw_error = False


def finish(hosts, tokens, status=0):
    # The C implementation uses hardware host id order, independent of tile order.
    valid = [host for host in hosts if host is not None]
    if len(valid) != len(hosts):
        status = -19
    if len(set(valid)) != len(valid):
        status = -22
    ordered = sorted(set(valid), key=id)
    for host in ordered:
        host.lock.acquire()
    try:
        if not status and any(host.failed or host.poisoned or host.raw_error for host in valid):
            status = -5
        for host, token in zip(hosts, tokens):
            if host is None:
                continue
            if status and status != -125:
                host.failed = True
            host._end(token, status)
        return status
    finally:
        for host in reversed(ordered):
            host.lock.release()


class Transfer:
    def __init__(self, hosts, count):
        self.hosts, self.count = hosts, count
        self.active = self.poisoned = False
        self.pending = set()
        self.tokens = []
        self.deadline = 0

    def end(self, status=0):
        if status and status != -125:
            self.poisoned = True
        if not self.active:
            return
        self.active = False
        self.pending.clear()
        status = finish(self.hosts, self.tokens, status)
        if status and status != -125:
            self.poisoned = True

    def kickoff(self, now=0, actual=True):
        if not actual:
            return
        if self.active:
            self.end(-75)
        self.tokens = [host.begin() for host in self.hosts]
        self.active = True
        self.pending = set(range(self.count))
        self.deadline = now + 84
        if self.poisoned or not self.pending:
            self.end(-5)

    def pp_done(self, phys, now=0, pending_count=1, batch_error=False, from_irq=True):
        if not self.active:
            return
        if not from_irq or now >= self.deadline:
            self.end(-110)
        elif batch_error:
            self.end(-5)
        elif pending_count > 0 and phys in range(self.count):
            self.pending.discard(phys)
            if not self.pending:
                self.end()

    def timeout(self, now):
        if self.active and now >= self.deadline:
            self.end(-110)

    def disable(self, quiescent=True):
        self.end(-125)
        if not quiescent:
            self.end(-110)


class Protocol(unittest.TestCase):
    def make(self, phys=2, links=1):
        hosts = [Host() for _ in range(links)]
        for host in hosts:
            self.assertEqual(host.register(1), 0)
        return hosts, Transfer(hosts, phys)

    def test_prepare_errors_before_registration_do_not_poison_first_frame(self):
        host = Host()
        host.raw_error = True
        host.error()
        host.error()
        self.assertFalse(host.failed or host.poisoned or host.raw_error)
        self.assertEqual(host.events, [])
        self.assertEqual(host.register(1), 0)
        transfer = Transfer([host], 1)
        transfer.kickoff()
        transfer.pp_done(0, now=1)
        self.assertEqual(host.events, [(1, 1, 0)])

    def test_registered_idle_errors_do_not_poison_normal_frames(self):
        hosts, transfer = self.make(phys=1)
        host = hosts[0]
        for now in (0, 20):
            host.error()
            self.assertFalse(host.failed or host.poisoned)
            transfer.kickoff(now=now)
            transfer.pp_done(0, now=now + 1)
        self.assertEqual(host.events, [(1, 1, 0), (1, 2, 0)])

    def test_pending_error_stays_poisoned_across_subscription_replacement(self):
        hosts, transfer = self.make(phys=1)
        host = hosts[0]
        transfer.kickoff()
        host.error()
        self.assertEqual(host.events, [(1, 1, -5)])
        self.assertTrue(host.failed and host.poisoned)
        transfer.disable()
        self.assertFalse(transfer.poisoned)
        host.unregister(1)
        self.assertEqual(host.register(2), 0)
        self.assertFalse(host.failed)
        self.assertTrue(host.poisoned)
        transfer.kickoff(now=90)
        transfer.pp_done(0, now=91)
        self.assertEqual(host.events, [(1, 1, -5), (2, 2, -5)])
        self.assertTrue(transfer.poisoned)

    def test_undispatched_live_error_still_blocks_first_frame(self):
        hosts, transfer = self.make(phys=1)
        host = hosts[0]
        transfer.kickoff()
        host.raw_error = True
        self.assertFalse(host.failed or host.poisoned)
        transfer.pp_done(0, now=1)
        self.assertEqual(host.events, [(1, 1, -5)])
        self.assertTrue(host.poisoned and transfer.poisoned)

    def test_no_kickoff_or_non_pixel_signals_cannot_succeed(self):
        hosts, transfer = self.make()
        for signal in ("TE", "CTL_START", "hw_done", "flip_done", "commit"):
            transfer.kickoff(actual=False)
            transfer.pp_done(0)
            transfer.pp_done(1)
            self.assertEqual(hosts[0].events, [], signal)

    def test_every_physical_encoder_including_slave_is_required(self):
        for order in permutations(range(3)):
            hosts, transfer = self.make(phys=3)
            transfer.kickoff()
            for phys in order[:-1]:
                transfer.pp_done(phys)
                self.assertEqual(hosts[0].events, [])
            transfer.pp_done(order[-1])
            self.assertEqual(hosts[0].events, [(1, 1, 0)])

    def test_pp_done_requires_an_outstanding_physical_kickoff(self):
        hosts, transfer = self.make(phys=1)
        transfer.kickoff()
        transfer.pp_done(0, pending_count=0)
        self.assertEqual(hosts[0].events, [])
        transfer.timeout(84)
        self.assertLess(hosts[0].events[-1][2], 0)

    def test_missing_slave_expires_even_after_master_completion(self):
        hosts, transfer = self.make()
        transfer.kickoff()
        transfer.pp_done(0)
        transfer.timeout(84)
        transfer.pp_done(1, now=90)
        self.assertEqual(hosts[0].events, [(1, 1, -110)])

    def test_late_irq_is_timeout_even_if_watchdog_has_not_run(self):
        hosts, transfer = self.make(phys=1)
        transfer.kickoff()
        transfer.pp_done(0, now=84)
        self.assertEqual(hosts[0].events, [(1, 1, -110)])

    def test_error_and_timeout_remain_poisoned_after_ordinary_disable(self):
        for failure in (-5, -110, -16):
            hosts, transfer = self.make(phys=1)
            transfer.kickoff()
            transfer.end(failure)
            transfer.kickoff(now=90)
            transfer.pp_done(0, now=91)
            self.assertFalse(any(status == 0 for _, _, status in hosts[0].events))
            transfer.disable(quiescent=False)
            transfer.kickoff(now=180)
            transfer.pp_done(0, now=181)
            self.assertFalse(any(status == 0 for _, _, status in hosts[0].events))
            transfer.disable()
            transfer.kickoff(now=270)
            transfer.pp_done(0, now=271)
            self.assertFalse(any(status == 0 for _, _, status in hosts[0].events))

    def test_clean_cancel_then_new_enable_can_complete(self):
        hosts, transfer = self.make(phys=1)
        transfer.kickoff()
        old = transfer.tokens[0]
        transfer.disable()
        hosts[0].unregister(1)
        hosts[0].register(2)
        transfer.kickoff(now=90)
        finish(hosts, [old])
        self.assertFalse(any(status == 0 for _, _, status in hosts[0].events))
        transfer.pp_done(0, now=91)
        self.assertEqual(hosts[0].events[-1], (2, 2, 0))

    def test_wait_recovery_never_supplies_a_hardware_success(self):
        hosts, transfer = self.make(phys=1)
        transfer.kickoff()
        transfer.pp_done(0, now=1, from_irq=False)
        self.assertEqual(hosts[0].events, [(1, 1, -110)])
        transfer.pp_done(0, now=2)
        self.assertEqual(len(hosts[0].events), 1)
        transfer.disable()
        transfer.kickoff(now=90)
        transfer.pp_done(0, now=91)
        self.assertFalse(any(status == 0 for _, _, status in hosts[0].events))

    def test_missing_or_duplicate_bonded_link_fails_every_valid_host(self):
        for duplicate in (False, True):
            host = Host()
            host.register(1)
            token = host.begin()
            links = [host, host if duplicate else None]
            self.assertEqual(finish(links, [token, token]), -22 if duplicate else -19)
            self.assertEqual(host.events[0][2], -22 if duplicate else -19)
            self.assertEqual(len(host.events), 1)

    def test_repeated_normal_success_allows_client_command_retry(self):
        hosts, transfer = self.make(phys=1)
        for now in (0, 20):
            transfer.kickoff(now=now)
            transfer.pp_done(0, now=now + 1)
        self.assertEqual(hosts[0].events, [(1, 1, 0), (1, 2, 0)])

    def test_new_subscription_cannot_adopt_already_started_transfer(self):
        host = Host()
        transfer = Transfer([host], 1)
        transfer.kickoff()
        host.register(2)
        transfer.pp_done(0)
        self.assertEqual(host.events, [])
        transfer.kickoff(now=20)
        transfer.pp_done(0, now=21)
        self.assertEqual(host.events, [(2, 1, 0)])

    def test_old_epoch_serial_and_transfer_token_are_rejected(self):
        for reuse_epoch in (False, True):
            hosts, transfer = self.make(phys=1)
            host = hosts[0]
            transfer.kickoff()
            old = transfer.tokens[0]
            host.unregister(1)
            host.register(1 if reuse_epoch else 2)
            transfer.pp_done(0)
            self.assertEqual(host.events, [])
            transfer.kickoff(now=20)
            finish([host], [old])
            self.assertEqual(host.events, [])
            transfer.pp_done(0, now=21)
            self.assertEqual(host.events[-1][0], 1 if reuse_epoch else 2)

    def test_stale_timer_cannot_expire_newer_transfer(self):
        hosts, transfer = self.make(phys=1)
        transfer.kickoff()
        transfer.pp_done(0, now=1)
        transfer.kickoff(now=80)
        transfer.timeout(84)
        transfer.pp_done(0, now=85)
        self.assertEqual([event[2] for event in hosts[0].events], [0, 0])

    def test_overlapping_transfer_fails_closed(self):
        hosts, transfer = self.make(phys=1)
        transfer.kickoff()
        transfer.kickoff(now=1)
        transfer.pp_done(0, now=2)
        self.assertEqual([event[2] for event in hosts[0].events], [-75, -5])

    def test_bonded_dsi_error_prevents_success_on_either_host(self):
        for raw_error in (False, True):
            hosts, transfer = self.make(links=2)
            transfer.kickoff()
            if raw_error:
                hosts[1].raw_error = True
            else:
                hosts[1].error()
            transfer.pp_done(0)
            transfer.pp_done(1)
            self.assertTrue(transfer.poisoned)
            self.assertTrue(all(events and all(e[2] < 0 for e in events)
                                for events in [h.events for h in hosts]))

    def test_same_irq_batch_error_precedes_every_pp_done_order(self):
        for order in permutations(range(2)):
            hosts, transfer = self.make()
            transfer.kickoff()
            for phys in order:
                transfer.pp_done(phys, batch_error=True)
            self.assertEqual(hosts[0].events, [(1, 1, -5)])

    def test_error_interleavings_never_report_a_partial_success(self):
        for order in permutations(("master", "slave", "error")):
            hosts, transfer = self.make()
            transfer.kickoff()
            complete_before_error = order.index("error") == 2
            for action in order:
                if action == "error":
                    transfer.end(-5)
                else:
                    transfer.pp_done(action == "slave")
            successes = [e for e in hosts[0].events if e[2] == 0]
            self.assertEqual(bool(successes), complete_before_error, order)

    def test_unregister_waits_for_running_callback(self):
        hosts, transfer = self.make(phys=1)
        host = hosts[0]
        entered, release, returned = Event(), Event(), Event()
        def callback():
            entered.set()
            if not release.wait(2):
                raise AssertionError("Callback barrier was not released")
        host.callback = callback
        transfer.kickoff()
        completion = Thread(target=lambda: transfer.pp_done(0))
        completion.start()
        self.assertTrue(entered.wait(2))
        def unregister():
            host.unregister(1)
            returned.set()
        cancellation = Thread(target=unregister)
        cancellation.start()
        try:
            self.assertFalse(returned.wait(0.05))
        finally:
            release.set()
            completion.join(2)
            cancellation.join(2)
        self.assertFalse(completion.is_alive())
        self.assertFalse(cancellation.is_alive())
        self.assertTrue(returned.is_set())
        count = len(host.events)
        finish([host], transfer.tokens)
        self.assertEqual(len(host.events), count)


DPU = "drivers/gpu/drm/msm/disp/dpu1/"
HOST = "drivers/gpu/drm/msm/dsi/dsi_host.c"


class SourceBinding(unittest.TestCase):
    def test_patch_format_and_optional_full_preimages(self):
        files = patch_files()
        self.assertEqual(len(files), 15)
        for name in files:
            self.assertTrue(name.startswith(("include/drm/", "drivers/gpu/drm/")))
            self.assertTrue(view(name))
        self.assertNotIn("panel-xiaomi", PATCH.read_text())

    def test_generic_api_has_paired_optional_ops_and_no_msm_dependency(self):
        header = view("include/drm/drm_mipi_dsi.h")
        core = view("drivers/gpu/drm/drm_mipi_dsi.c")
        self.assertIn("u64 epoch;", header)
        self.assertIn("u64 sequence;", header)
        self.assertIn("int status;", header)
        register = function(core, "mipi_dsi_register_frame_transfer")
        self.assertIn("!ops->register_frame_transfer", register)
        self.assertIn("!ops->unregister_frame_transfer", register)
        self.assertIn("-EOPNOTSUPP", register)
        self.assertIn("!notify || !epoch", register)
        self.assertNotIn("msm_", core)

    def test_non_dsi_configuration_has_all_bridge_stubs(self):
        header = view("drivers/gpu/drm/msm/msm_drv.h")
        for name in ("support", "begin", "end"):
            self.assertRegex(header, r"static inline [^;{}]*msm_dsi_frame_transfer_" + name)

    def test_actual_host_token_gate_truth_table(self):
        body = function(view(HOST), "msm_dsi_frame_transfer_end")
        gate = re.search(r"if \((token->sequence &&.*?)\)\s*dsi_frame_end_locked", body, re.S)[1]
        for sequence, serial_match, sequence_match in product((0, 1), repeat=3):
            values = {"token->sequence": sequence,
                      "token->serial": 2 if serial_match else 3,
                      "msm_host->frame_serial": 2,
                      "msm_host->frame_token.sequence": sequence if sequence_match else 9}
            self.assertEqual(condition(gate, values), bool(sequence and serial_match and sequence_match))

    def test_bonded_group_checks_all_host_errors_before_any_result(self):
        body = function(view(HOST), "msm_dsi_frame_transfer_end")
        self.assertLess(body.index("spin_lock_nested"), body.index("dsi_read"))
        self.assertLess(body.index("dsi_read"), body.index("dsi_frame_end_locked"))
        self.assertIn("msm_host->frame_failed", body)
        self.assertIn("msm_host->frame_poisoned", body)
        self.assertIn("DSI_IRQ_ERROR", body)
        self.assertIn("DSI_MAX - 1", body)
        source = view(HOST)
        latch = source.index("Latch failure before ack")
        self.assertLess(source.index("dsi_frame_end_locked(msm_host, -EIO)", latch),
                        source.index("dsi_write(msm_host, REG_DSI_INTR_CTRL, isr)", latch))

    def test_dsi_irq_only_latches_subscribed_pending_transfers(self):
        source = view(HOST)
        irq = (function(source, "dsi_host_irq") if KERNEL_SOURCE is not None
               else source[source.index("Latch failure before ack"):])
        gate = re.search(
            r"if \((msm_host->frame_notify && msm_host->frame_pending)\)\s*"
            r"dsi_frame_end_locked\(msm_host, -EIO\)", irq)[1]
        for subscribed, pending in product((0, 1), repeat=2):
            self.assertEqual(condition(gate, {
                "msm_host->frame_notify": subscribed,
                "msm_host->frame_pending": pending,
            }), bool(subscribed and pending))
        self.assertNotIn("frame_failed = true", irq)
        self.assertLess(irq.index("spin_lock(&msm_host->frame_lock)"),
                        irq.index(gate))
        self.assertLess(irq.index("dsi_frame_end_locked(msm_host, -EIO)"),
                        irq.index("spin_unlock(&msm_host->frame_lock)"))

    def test_new_subscription_resets_ledger_without_clearing_failure_poison(self):
        source = view(HOST)
        register = function(source, "dsi_register_frame_transfer")
        clear = register.index("msm_host->frame_failed = false")
        self.assertLess(register.index("spin_lock_irqsave"), clear)
        self.assertLess(clear, register.index("msm_host->frame_notify = notify"))
        self.assertLess(clear, register.index("spin_unlock_irqrestore"))
        self.assertNotIn("frame_poisoned = false", register)
        end = function(source, "dsi_frame_end_locked")
        self.assertLess(end.index("if (!msm_host->frame_pending)"),
                        end.index("msm_host->frame_poisoned = true"))
        self.assertIn("status && status != -ECANCELED", end)

    def test_aggregate_has_all_phys_gate_and_pp_only_success(self):
        source = view(DPU + "dpu_encoder.c")
        begin = function(source, "dpu_frame_begin_locked")
        done = function(source, "dpu_encoder_frame_transfer_done")
        self.assertIn("num_phys_encs", begin)
        self.assertIn("transfer_pending |= BIT(i)", begin)
        self.assertNotIn("is_master", begin)
        self.assertIn("transfer_poisoned", begin)
        self.assertIn("pending_kickoff_cnt) > 0", done)
        self.assertIn("if (!dpu_enc->transfer_pending)", done)
        # Only the encoder that actually reported PP_DONE may drop its bit; a
        # blanket reset would let one slave completion release the aggregate.
        self.assertIn("dpu_enc->transfer_pending &= ~BIT(i)", done)
        self.assertNotIn("transfer_pending = 0", done)
        self.assertLess(done.index("phys_encs[i] == ready_phys"),
                        done.index("transfer_pending &= ~BIT(i)"))
        self.assertLess(done.index("transfer_deadline"), done.index("dpu_frame_end_locked(dpu_enc, 0)"))
        phys = view(DPU + "dpu_encoder_phys_cmd.c")
        self.assertEqual(phys.count("dpu_encoder_frame_transfer_done(phys_enc->parent, phys_enc)"), 1)
        self.assertIn('DPU_ATRACE_BEGIN("pp_done_irq")', phys)

    def test_timeout_and_cleanup_are_independent_and_synchronous(self):
        source = view(DPU + "dpu_encoder.c")
        timer = function(source, "dpu_frame_timeout")
        self.assertIn("time_after_eq(jiffies, dpu_enc->transfer_deadline)", timer)
        self.assertIn("-ETIMEDOUT", timer)
        self.assertIn("timer_delete_sync(&dpu_enc->transfer_timer)", source)
        self.assertIn("timer_shutdown_sync(&dpu_enc->transfer_timer)", source)
        self.assertIn("drmm_add_action_or_reset", source)
        self.assertNotIn("transfer_poisoned = false", source)
        self.assertIn("remains poisoned until driver reinitialization", source)
        disable = (function(source, "dpu_encoder_virt_atomic_disable")
                   if KERNEL_SOURCE is not None else source)
        self.assertIn("ret = dpu_encoder_wait_for_tx_complete(drm_enc)", disable)
        self.assertIn("dpu_encoder_frame_transfer_error(drm_enc, ret)", disable)

    def test_legacy_frame_done_timeout_cannot_poison_new_transfer(self):
        source = view(DPU + "dpu_encoder.c")
        self.assertNotRegex(source,
                            r"dpu_encoder_frame_transfer_error\(drm_enc,\s*-ETIMEDOUT\)")
        if KERNEL_SOURCE is not None:
            legacy = function(source, "dpu_encoder_frame_done_timeout")
            self.assertNotRegex(legacy, r"\b(?:dpu_encoder_frame_transfer_\w+|dpu_frame_\w+)")
            self.assertIn("dpu_crtc_frame_event_cb", legacy)
            original = (KERNEL_SOURCE / (DPU + "dpu_encoder.c")).read_text()
            self.assertEqual(legacy, function(original, "dpu_encoder_frame_done_timeout"))
        timeout = function(source, "dpu_frame_timeout")
        self.assertRegex(timeout,
                         r"(?s)if \(dpu_enc->transfer_active &&\s*"
                         r"time_after_eq\(jiffies, dpu_enc->transfer_deadline\)\)\s*"
                         r"dpu_frame_end_locked\(dpu_enc, -ETIMEDOUT\)")

    def test_full_irq_batch_and_new_pending_errors_are_checked(self):
        source = view(DPU + "dpu_hw_interrupts.c")
        snapshot = source.index("intr->save_irq_status[reg_idx] = irq_status")
        dispatch = source.index("irq_status = intr->save_irq_status[reg_idx]")
        self.assertLess(snapshot, dispatch)
        between = re.sub(r"/\*.*?\*/", "", source[snapshot:dispatch], flags=re.S)
        self.assertRegex(between,
                         r"}\s*for \(reg_idx = 0; reg_idx < MDP_INTR_MAX; reg_idx\+\+\) \{")
        if KERNEL_SOURCE is not None:
            self.assertLess(dispatch, source.index(
                "dpu_core_irq_callback_handler(dpu_kms, irq_idx)"))
        pending = function(source, "dpu_core_irq_pending")
        self.assertIn("lockdep_assert_held", pending)
        self.assertIn("save_irq_status", pending)
        self.assertIn("DPU_REG_READ", pending)
        self.assertNotIn("spin_lock", pending)
        done = function(view(DPU + "dpu_encoder.c"), "dpu_encoder_frame_transfer_done")
        self.assertLess(done.index("INTR_IDX_UNDERRUN"), done.index("dpu_frame_end_locked(dpu_enc, 0)"))

    def test_autorefresh_timeouts_and_slave_ambiguity_fail_closed(self):
        for name in ("intf", "pingpong"):
            source = view(DPU + "dpu_hw_" + name + ".c")
            self.assertIn("ret = -ETIMEDOUT", source)
            self.assertIn("return ret;", source)
        phys = view(DPU + "dpu_encoder_phys_cmd.c")
        ready = function(phys, "dpu_encoder_phys_cmd_enable_te")
        self.assertIn("get_autorefresh_config", ready)
        self.assertIn("? -EBUSY : 0", ready)
        self.assertIn("dpu_core_irq_read(phys_enc->dpu_kms", phys)
        self.assertIn("dpu_encoder_frame_transfer_error(phys_enc->parent, ret)", phys)

    def test_wait_recovery_and_actual_irq_use_separate_completion_entries(self):
        phys = view(DPU + "dpu_encoder_phys_cmd.c")
        irq = function(phys, "dpu_encoder_phys_cmd_pp_tx_done_irq")
        recover = function(phys, "dpu_encoder_phys_cmd_pp_tx_done_recover")
        done = function(phys, "dpu_encoder_phys_cmd_pp_tx_done")
        self.assertIn("dpu_encoder_phys_cmd_pp_tx_done(arg, true)", irq)
        self.assertIn("dpu_encoder_phys_cmd_pp_tx_done(arg, false)", recover)
        self.assertRegex(done, r"(?s)if \(from_irq\)\s*dpu_encoder_frame_transfer_done.*?else\s*dpu_encoder_frame_transfer_error")
        self.assertIn("-ETIMEDOUT", done)
        self.assertIn("dpu_encoder_phys_cmd_pp_tx_done_recover,", phys)
        if KERNEL_SOURCE is not None:
            self.assertIn("dpu_encoder_phys_cmd_pp_tx_done_irq,", phys)
            wait = function(phys, "_dpu_encoder_phys_cmd_wait_for_idle")
            self.assertIn("dpu_encoder_phys_cmd_pp_tx_done_recover", wait)
            self.assertNotIn("dpu_encoder_phys_cmd_pp_tx_done_irq", wait)
            self.assertLess(done.index("dpu_encoder_frame_done_callback"),
                            done.index("spin_lock_irqsave"))

    def test_absent_dsi_and_host_are_checked_before_private_access(self):
        host = view(HOST)
        for name in ("support", "begin"):
            body = function(host, "msm_dsi_frame_transfer_" + name)
            self.assertLess(body.index("if (!dsi || !dsi->host)"),
                            body.index("to_msm_dsi_host(dsi->host)"))
        end = function(host, "msm_dsi_frame_transfer_end")
        self.assertIn("!dsis || !tokens || !count || count > DSI_MAX", end)
        self.assertIn("!dsis[i] || !dsis[i]->host", end)
        self.assertIn("dsis[i]->id < 0 || dsis[i]->id >= DSI_MAX", end)
        self.assertIn("status = -ENODEV", end)
        self.assertIn("status = -EINVAL", end)
        self.assertIn("hosts[0] == msm_host || hosts[1] == msm_host", end)
        kms = view(DPU + "dpu_kms.c")
        self.assertIn("info.num_of_h_tiles == 2 && priv->kms->dsi[other]", kms)
        begin = function(view(DPU + "dpu_encoder.c"), "dpu_frame_begin_locked")
        self.assertIn("if (!dsi)", begin)
        self.assertIn("status = -ENODEV", begin)

    def test_unregister_clears_callback_under_same_callback_lock(self):
        source = view(HOST)
        cancel = function(source, "dsi_unregister_frame_transfer")
        self.assertLess(cancel.index("spin_lock_irqsave"), cancel.index("frame_notify = NULL"))
        self.assertLess(cancel.index("frame_notify = NULL"), cancel.index("spin_unlock_irqrestore"))
        self.assertIn("frame_epoch == epoch", cancel)
        emit = function(source, "dsi_frame_end_locked")
        self.assertIn("lockdep_assert_held", emit)
        self.assertIn("frame_token.serial == msm_host->frame_serial", emit)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel-source", type=Path,
                        help="Optional caller-selected kernel tree, read-only preimage checks")
    args, remaining = parser.parse_known_args()
    KERNEL_SOURCE = args.kernel_source
    unittest.main(argv=[sys.argv[0], *remaining])
