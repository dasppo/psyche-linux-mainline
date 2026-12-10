# SPDX-License-Identifier: GPL-3.0-only
import contextlib
import errno
import logging
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "shared/rootfs/usr/local/sbin/psyche-charge-guard"


def load_guard():
    module = types.ModuleType("charge_guard_test")
    module.__file__ = str(GUARD)
    sys.modules[module.__name__] = module
    exec(compile(GUARD.read_text(), str(GUARD), "exec"), module.__dict__)
    return module


class ChargeGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.battery = self.root / "battery"
        self.battery.mkdir()
        (self.battery / "type").write_text("Battery\n")
        self.sample()
        charger = self.root / "charger"
        charger.mkdir()
        self.control = charger / "charge_behaviour"
        self.control.write_text("[auto] inhibit-charge force-discharge\n")
        self.input_limit = charger / "input_current_limit"
        self.input_limit.write_text("500000\n")
        self.module = load_guard()
        self.state = self.root / "guard.state"
        self.guard = self.module.ChargeGuard(self.root, state=self.state)
        self.writes = []
        self.write_errors = []
        self.ignored_writes = 0
        self.input_writes = []
        self.input_write_errors = []
        self.ignored_input_writes = 0
        self.input_readback_override = None
        self.raw_write = Path.write_text
        self.raw_read = Path.read_text

        def write_control(path, data, *args, **kwargs):
            if path.name == "input_current_limit":
                self.input_writes.append((path, int(data)))
                if path == self.input_limit and self.input_write_errors:
                    raise self.input_write_errors.pop(0)
                if path == self.input_limit and self.ignored_input_writes:
                    self.ignored_input_writes -= 1
                    return len(data)
                if path == self.input_limit and self.input_readback_override is not None:
                    data = str(self.input_readback_override) + "\n"
                return self.raw_write(path, data, *args, **kwargs)
            if path.name != "charge_behaviour":
                return self.raw_write(path, data, *args, **kwargs)
            mode = data.strip()
            self.writes.append((path, mode))
            if path == self.control and self.write_errors:
                raise self.write_errors.pop(0)
            if path == self.control and self.ignored_writes:
                self.ignored_writes -= 1
                return len(data)
            self.set_mode(mode, path)
            return len(data)

        self.write_patch = patch.object(Path, "write_text", write_control)
        self.write_patch.start()
        self.addCleanup(self.write_patch.stop)
        self.log = logging.getLogger("psyche-charge-guard")
        self.log.disabled = True
        self.addCleanup(setattr, self.log, "disabled", False)

    def sample(self, voltage=4200000, temperature=250):
        (self.battery / "voltage_now").write_text(str(voltage) + "\n")
        (self.battery / "temp").write_text(str(temperature) + "\n")

    def set_mode(self, mode, control=None):
        control = self.control if control is None else control
        modes = ["auto", "inhibit-charge", "force-discharge"]
        text = " ".join(f"[{item}]" if item == mode else item for item in modes)
        self.raw_write(control, text + "\n")

    def modes_written(self):
        return [mode for _path, mode in self.writes]

    def test_voltage_and_temperature_thresholds_inhibit(self):
        for voltage, temperature in ((4450000, 250), (4500000, 250),
                                     (4200000, 450), (4200000, 0),
                                     (4200000, -20)):
            with self.subTest(voltage=voltage, temperature=temperature):
                self.set_mode("auto")
                self.sample(voltage, temperature)
                self.guard.poll()
                self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_healthy_initial_sample_keeps_auto(self):
        self.guard.poll()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.module.read_behaviour(self.control), "auto")

    @contextlib.contextmanager
    def split_input_limits(self, source=500000, user=3000000):
        """Model a setter for the user cap and readback of min(source, user)."""
        caps = types.SimpleNamespace(source=source, user=user, present=True)
        write = Path.write_text

        def read_limit(path, *args, **kwargs):
            if path == self.input_limit:
                if not caps.present:
                    raise FileNotFoundError("simulated controller removal")
                return str(min(caps.source, caps.user)) + "\n"
            return self.raw_read(path, *args, **kwargs)

        def write_limit(path, data, *args, **kwargs):
            result = write(path, data, *args, **kwargs)
            if path == self.input_limit:
                caps.user = int(data)
            return result

        with patch.object(Path, "read_text", read_limit), \
                patch.object(Path, "write_text", write_limit):
            yield caps

    def test_source_cap_does_not_hide_an_unset_user_ceiling(self):
        for source in (0, 100000, 500000):
            with self.subTest(source=source), self.split_input_limits(source) as caps:
                self.guard.poll()
                self.assertEqual(caps.user, source)
                caps.source = 1500000
                self.assertLessEqual(int(self.input_limit.read_text()), 500000)
        self.assertEqual(self.writes, [])

    def test_split_caps_keep_a_lower_user_request(self):
        with self.split_input_limits(source=1500000, user=250000) as caps:
            self.guard.poll()
            self.assertEqual(caps.user, 250000)
        self.assertEqual(self.writes, [])

    def test_user_ceiling_is_reestablished_after_reprobe(self):
        with self.split_input_limits() as caps:
            self.guard.poll()
            caps.present = False
            self.guard.poll()
            caps.user = 3000000
            caps.present = True
            self.guard.poll()
            caps.source = 1500000
            self.assertEqual(int(self.input_limit.read_text()), 500000)
        self.assertEqual(self.input_writes, [(self.input_limit, 500000)] * 2)

    def test_user_ceiling_survives_reprobe_between_polls_and_process_restart(self):
        with self.split_input_limits() as caps:
            self.guard.poll()
            for restart in (False, True):
                with self.subTest(restart=restart):
                    caps.source = 500000
                    caps.user = 3000000
                    if restart:
                        self.guard = self.module.ChargeGuard(self.root, state=self.state)
                    self.guard.poll()
                    caps.source = 1500000
                    self.assertEqual(int(self.input_limit.read_text()), 500000)
        self.assertEqual(self.input_writes, [(self.input_limit, 500000)] * 3)

    def test_failed_user_ceiling_write_inhibits_even_with_a_low_source_cap(self):
        with self.split_input_limits() as caps:
            self.input_write_errors = [OSError(errno.EIO, "simulated input write error")]
            self.guard.poll()
            self.assertEqual(caps.user, 3000000)
            self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
            self.guard.poll()
            caps.source = 1500000
            self.assertEqual(int(self.input_limit.read_text()), 500000)
            self.assertEqual(self.module.read_behaviour(self.control), "auto")

    def test_short_input_write_inhibits(self):
        write = Path.write_text

        def short_write(path, data, *args, **kwargs):
            if path == self.input_limit:
                return len(data) - 1
            return write(path, data, *args, **kwargs)

        with patch.object(Path, "write_text", short_write):
            self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_input_ceiling_is_reapplied_after_boot_and_process_restart(self):
        for restart in (False, True, False):
            self.raw_write(self.input_limit, "1500000\n")
            if restart:
                self.guard = self.module.ChargeGuard(self.root, state=self.state)
            self.guard.poll()
            self.assertEqual(self.input_limit.read_text(), "500000\n")
        self.assertEqual(self.input_writes, [(self.input_limit, 500000)] * 3)
        self.assertEqual(self.writes, [])

    def test_input_ceiling_preserves_lower_requests(self):
        for current in (0, 250000, 500000):
            with self.subTest(current=current):
                self.raw_write(self.input_limit, str(current) + "\n")
                self.guard.poll()
                self.assertEqual(int(self.input_limit.read_text()), current)
        self.assertEqual(self.input_writes,
                         [(self.input_limit, current) for current in (0, 250000, 500000)])
        self.assertEqual(self.writes, [])

    def test_failed_input_write_inhibits_and_retries(self):
        self.raw_write(self.input_limit, "1500000\n")
        self.input_write_errors = [OSError(errno.EIO, "simulated input write error")]
        self.log.disabled = False
        with self.assertLogs(self.log, level="ERROR") as messages:
            self.guard.poll()
        self.assertFalse(any("Verified" in message for message in messages.output))
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.assertEqual(int(self.input_limit.read_text()), 1500000)
        self.guard.poll()
        self.assertEqual(int(self.input_limit.read_text()), 500000)
        self.assertEqual(self.modes_written(), ["inhibit-charge", "auto"])

    def test_ignored_input_write_is_detected_and_retried(self):
        self.raw_write(self.input_limit, "1500000\n")
        self.ignored_input_writes = 1
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.assertEqual(int(self.input_limit.read_text()), 1500000)
        self.guard.poll()
        self.assertEqual(int(self.input_limit.read_text()), 500000)
        self.assertEqual(self.modes_written(), ["inhibit-charge", "auto"])

    def test_input_read_error_inhibits(self):
        def read_error(path, *args, **kwargs):
            if path == self.input_limit:
                raise OSError(errno.EIO, "simulated input read error")
            return self.raw_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", read_error):
            self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge", "auto"])

    def test_invalid_input_reading_inhibits(self):
        for content in ("", "broken", "-1", "4.2", "\ufffd"):
            with self.subTest(content=content):
                self.set_mode("auto")
                self.raw_write(self.input_limit, content)
                self.guard.poll()
                self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_input_readback_error_inhibits_and_is_rechecked(self):
        self.raw_write(self.input_limit, "1500000\n")

        def read_error(path, *args, **kwargs):
            if path == self.input_limit and self.input_writes:
                raise OSError(errno.EIO, "simulated input readback error")
            return self.raw_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", read_error):
            self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.assertEqual(int(self.input_limit.read_text()), 500000)
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge", "auto"])

    def test_input_cap_accepts_hardware_rounding_down(self):
        self.guard = self.module.ChargeGuard(self.root, self.module.Limits(max_input_ua=525000),
                                                             state=self.state)
        self.raw_write(self.input_limit, "1500000\n")
        self.input_readback_override = 500000
        self.guard.poll()
        self.assertEqual(int(self.input_limit.read_text()), 500000)
        self.assertEqual(self.writes, [])

    def test_missing_input_readback_inhibits_after_a_write(self):
        self.raw_write(self.input_limit, "1500000\n")

        def missing_readback(path, *args, **kwargs):
            if path == self.input_limit and self.input_writes:
                raise FileNotFoundError("simulated controller removal during readback")
            return self.raw_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", missing_readback):
            self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_input_cap_rejects_readback_above_ceiling(self):
        self.guard = self.module.ChargeGuard(self.root, self.module.Limits(max_input_ua=525000),
                                                             state=self.state)
        self.raw_write(self.input_limit, "1500000\n")
        self.input_readback_override = 550000
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.input_readback_override = None
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "auto")

    def test_input_control_is_capped_when_it_appears(self):
        self.input_limit.unlink()
        self.guard.poll()
        self.assertEqual(self.writes, [])
        self.raw_write(self.input_limit, "1500000\n")
        self.guard.poll()
        self.assertEqual(int(self.input_limit.read_text()), 500000)

    def test_input_failure_does_not_skip_other_chargers(self):
        extra = self.root / "second-charger/charge_behaviour"
        extra.parent.mkdir()
        self.set_mode("auto", extra)
        extra_limit = extra.with_name("input_current_limit")
        self.raw_write(extra_limit, "1500000\n")
        self.raw_write(self.input_limit, "1500000\n")
        self.input_write_errors = [OSError(errno.EIO, "simulated first charger error")]
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.assertEqual(self.module.read_behaviour(extra), "auto")
        self.assertEqual(int(extra_limit.read_text()), 500000)

    def test_capping_input_preserves_existing_inhibition(self):
        self.raw_write(self.input_limit, "1500000\n")
        self.set_mode("inhibit-charge")
        self.guard.poll()
        self.assertEqual(int(self.input_limit.read_text()), 500000)
        self.assertEqual(self.writes, [])

    def test_uncontrolled_supply_input_is_not_written(self):
        unrelated = self.battery / "input_current_limit"
        self.raw_write(unrelated, "1500000\n")
        self.guard.poll()
        self.assertEqual(int(unrelated.read_text()), 1500000)
        self.assertEqual(self.input_writes, [(self.input_limit, 500000)])

    def test_input_current_environment_and_validation(self):
        self.assertEqual(self.module.Limits().max_input_ua, 500000)
        for current in (0, 250000, 3000000):
            limits = self.module.Limits.from_environment({"PSYCHE_GUARD_MAX_INPUT_UA": str(current)})
            self.assertEqual(limits.max_input_ua, current)
        for value in ("-1", "3000001", "broken", "nan"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.module.Limits.from_environment({"PSYCHE_GUARD_MAX_INPUT_UA": value})

    def test_missing_or_malformed_telemetry_inhibits(self):
        for name in ("voltage_now", "temp"):
            for content in (None, "", "not-a-number", "4.2", "\ufffd"):
                with self.subTest(name=name, content=content):
                    self.sample()
                    self.set_mode("auto")
                    path = self.battery / name
                    if content is None:
                        path.unlink()
                    else:
                        path.write_text(content)
                    self.guard.poll()
                    self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_nonpositive_voltage_is_invalid(self):
        for voltage in (0, -1):
            with self.subTest(voltage=voltage):
                self.set_mode("auto")
                self.sample(voltage=voltage)
                self.guard.poll()
                self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_lost_telemetry_after_stop_never_resumes(self):
        self.sample(voltage=4460000)
        self.guard.poll()
        (self.battery / "voltage_now").unlink()
        (self.battery / "temp").unlink()
        self.guard.poll()
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge"])
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_missing_battery_inhibits_and_recovers_when_it_returns(self):
        (self.battery / "type").unlink()
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge"])
        (self.battery / "type").write_text("Battery\n")
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge", "auto"])

    def test_failed_stop_is_logged_and_retried_until_verified(self):
        self.sample(voltage=4460000)
        self.write_errors = [OSError(errno.EIO, "simulated write error"),
                             PermissionError(errno.EPERM, "simulated access error")]
        self.log.disabled = False
        for _attempt in range(2):
            with self.assertLogs(self.log, level="ERROR") as messages:
                self.guard.poll()
            self.assertIn("retrying next poll", messages.output[0])
            self.assertFalse(any("Verified" in item for item in messages.output))
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge"] * 3)
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_successful_write_with_wrong_readback_is_retried(self):
        self.sample(voltage=4460000)
        self.ignored_writes = 1
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "auto")
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge"] * 2)
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_inhibition_readback_failure_does_not_prevent_recovery(self):
        self.sample(voltage=4460000)

        def failed_readback(path, *args, **kwargs):
            if path == self.control and self.writes:
                raise OSError(errno.EIO, "simulated readback error")
            return self.raw_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", failed_readback):
            self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.guard.poll()
        self.sample()
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge", "auto"])

    def test_charge_mode_read_error_requests_inhibition(self):
        def read_error(path, *args, **kwargs):
            if path == self.control:
                raise OSError(errno.EIO, "simulated control read error")
            return self.raw_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", read_error):
            self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge"])
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_failed_mode_read_never_adopts_external_inhibition(self):
        for malformed in (False, True):
            for restart in (False, True):
                with self.subTest(malformed=malformed, restart=restart):
                    self.guard = self.module.ChargeGuard(self.root, state=self.state)
                    self.set_mode("inhibit-charge")
                    self.sample(voltage=4460000)
                    self.writes.clear()
                    reads = 0

                    def fail_selected_mode(path, *args, **kwargs):
                        nonlocal reads
                        if path == self.control:
                            reads += 1
                            if reads == 2:
                                if malformed:
                                    return "[auto] [inhibit-charge]\n"
                                raise OSError(errno.EIO, "simulated mode read failure")
                        return self.raw_read(path, *args, **kwargs)

                    with patch.object(Path, "read_text", fail_selected_mode):
                        self.guard.poll()
                    self.assertEqual(self.guard.requested_inhibition, set())
                    self.assertFalse(self.state.exists())
                    if restart:
                        self.guard = self.module.ChargeGuard(self.root, state=self.state)
                    self.sample()
                    self.guard.poll()
                    self.assertEqual(self.modes_written(), ["inhibit-charge"])
                    self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
                    self.assertEqual(self.guard.requested_inhibition, set())

    def test_unknown_initial_auto_is_inhibited_without_ownership(self):
        for malformed in (False, True):
            for restart in (False, True):
                with self.subTest(malformed=malformed, restart=restart):
                    self.guard = self.module.ChargeGuard(self.root, state=self.state)
                    self.set_mode("auto")
                    self.sample()
                    self.writes.clear()
                    reads = 0

                    def fail_selected_mode(path, *args, **kwargs):
                        nonlocal reads
                        if path == self.control:
                            reads += 1
                            if reads == 2:
                                if malformed:
                                    return "[auto] [inhibit-charge]\n"
                                raise OSError(errno.EIO, "simulated mode read failure")
                        return self.raw_read(path, *args, **kwargs)

                    with patch.object(Path, "read_text", fail_selected_mode):
                        self.guard.poll()
                    self.assertEqual(self.guard.requested_inhibition, set())
                    self.assertFalse(self.state.exists())
                    if restart:
                        self.guard = self.module.ChargeGuard(self.root, state=self.state)
                    self.guard.poll()
                    self.assertEqual(self.modes_written(), ["inhibit-charge"])
                    self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
                    self.assertEqual(self.guard.requested_inhibition, set())

    def test_failed_mode_read_preserves_existing_ownership(self):
        for malformed in (False, True):
            with self.subTest(malformed=malformed):
                self.guard = self.module.ChargeGuard(self.root, state=self.state)
                self.set_mode("auto")
                self.writes.clear()
                self.sample(voltage=4460000)
                self.guard.poll()
                reads = 0

                def fail_selected_mode(path, *args, **kwargs):
                    nonlocal reads
                    if path == self.control:
                        reads += 1
                        if reads == 2:
                            if malformed:
                                return "[auto] [inhibit-charge]\n"
                            raise OSError(errno.EIO, "simulated mode read failure")
                    return self.raw_read(path, *args, **kwargs)

                with patch.object(Path, "read_text", fail_selected_mode):
                    self.guard.poll()
                self.assertEqual(self.guard.requested_inhibition, {self.control})
                self.guard = self.module.ChargeGuard(self.root, state=self.state)
                self.sample()
                self.guard.poll()
                self.assertEqual(self.modes_written(), ["inhibit-charge", "inhibit-charge", "auto"])
                self.assertEqual(self.state.read_text(), "")

    def test_ambiguous_charge_state_is_inhibited(self):
        for text in ("auto inhibit-charge", "[auto] [inhibit-charge]"):
            with self.subTest(text=text):
                self.raw_write(self.control, text)
                self.guard.poll()
                self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_external_auto_during_unsafe_sample_is_inhibited_again(self):
        self.sample(voltage=4460000)
        self.guard.poll()
        self.set_mode("auto")
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge"] * 2)

    def test_hysteresis_holds_until_voltage_and_temperature_recover(self):
        self.sample(voltage=4460000)
        self.guard.poll()
        for voltage, temperature in ((4400000, 250), (4350000, 420), (4350000, 30)):
            self.sample(voltage, temperature)
            self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge"])
        self.sample(4350000, 250)
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge", "auto"])

    def test_failed_resume_is_retried_until_verified(self):
        self.sample(voltage=4460000)
        self.guard.poll()
        self.sample()
        self.write_errors = [OSError(errno.EIO, "simulated resume error")]
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge", "auto", "auto"])
        self.assertEqual(self.module.read_behaviour(self.control), "auto")

    def test_restart_preserves_preexisting_inhibition(self):
        self.set_mode("inhibit-charge")
        self.guard = self.module.ChargeGuard(self.root, state=self.state)
        self.guard.poll()
        self.assertEqual(self.writes, [])

    def test_restart_resumes_its_own_inhibition_after_the_battery_cools(self):
        self.sample(voltage=4460000)
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.guard = self.module.ChargeGuard(self.root, state=self.state)
        self.sample()
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge", "auto"])
        self.assertEqual(self.module.read_behaviour(self.control), "auto")

    def test_restart_keeps_its_own_inhibition_while_the_sample_is_unsafe(self):
        self.sample(voltage=4460000)
        self.guard.poll()
        self.guard = self.module.ChargeGuard(self.root, state=self.state)
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge"])
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_inhibition_state_file_is_private_and_holds_only_known_controls(self):
        self.sample(voltage=4460000)
        self.guard.poll()
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.read_text(), self.control.as_posix() + "\n")

    def test_unwritable_state_directory_does_not_stop_guarding(self):
        state = self.root / "missing" / "guard.state"
        self.guard = self.module.ChargeGuard(self.root, state=state)
        self.sample(voltage=4460000)
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")
        self.assertEqual(self.module.ChargeGuard(
            self.root, state=state).requested_inhibition, set())

    def test_stale_state_entries_never_drive_a_write(self):
        self.state.write_text("/sys/class/power_supply/stale/charge_behaviour\n"
                              "/etc/passwd\n")
        self.guard = self.module.ChargeGuard(self.root, state=self.state)
        self.guard.poll()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.state.read_text(), "")
        self.assertEqual(self.module.read_behaviour(self.control), "auto")

    def test_failed_state_write_is_retried_on_the_next_poll(self):
        self.sample(voltage=4460000)
        real_replace = self.module.os.replace

        def failing_replace(source, destination):
            if destination == self.state:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_replace(source, destination)

        with patch.object(self.module.os, "replace", failing_replace):
            self.guard.poll()
        self.assertIn(self.control, self.guard.requested_inhibition)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

        self.guard.poll()
        self.assertEqual(self.state.read_text(), self.control.as_posix() + "\n")

    def test_removed_inhibition_is_persisted_after_a_failed_write(self):
        self.state.write_text(self.control.as_posix() + "\n")
        self.set_mode("inhibit-charge")
        guard = self.module.ChargeGuard(self.root, state=self.state)
        real_replace = self.module.os.replace
        failures = []

        def failing_replace(source, destination):
            if destination == self.state and not failures:
                failures.append(destination)
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_replace(source, destination)

        with patch.object(self.module.os, "replace", failing_replace):
            guard.poll()
        self.assertNotIn(self.control, guard.requested_inhibition)
        self.assertEqual(self.modes_written(), ["auto"])
        self.assertEqual(self.state.read_text(), self.control.as_posix() + "\n")

        guard.poll()
        self.assertEqual(self.state.read_text(), "")

    def test_external_force_discharge_is_preserved_on_recovery(self):
        self.sample(voltage=4460000)
        self.guard.poll()
        self.set_mode("force-discharge")
        self.sample()
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge"])
        self.assertEqual(self.module.read_behaviour(self.control), "force-discharge")

    def test_one_failed_charger_does_not_skip_other_chargers(self):
        extra = self.root / "second-charger/charge_behaviour"
        extra.parent.mkdir()
        self.set_mode("auto", extra)
        self.sample(voltage=4460000)
        self.write_errors = [OSError(errno.EIO, "simulated first charger error")]
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "auto")
        self.assertEqual(self.module.read_behaviour(extra), "inhibit-charge")
        self.guard.poll()
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_absent_controller_is_rechecked_when_it_appears(self):
        self.control.unlink()
        self.sample(voltage=4460000)
        self.guard.poll()
        self.assertEqual(self.writes, [])
        self.set_mode("auto")
        self.guard.poll()
        self.assertEqual(self.modes_written(), ["inhibit-charge"])

    def test_environment_retains_defaults_and_valid_overrides(self):
        self.assertEqual(self.module.Limits.from_environment({}), self.module.Limits())
        limits = self.module.Limits.from_environment({
            "PSYCHE_GUARD_MAX_UV": "4400000",
            "PSYCHE_GUARD_RECHARGE_UV": "4300000",
            "PSYCHE_GUARD_MAX_TEMP_DC": "400",
            "PSYCHE_GUARD_MIN_TEMP_DC": "-20",
            "PSYCHE_GUARD_POLL_SEC": "0.5",
        })
        self.assertEqual(limits, self.module.Limits(4400000, 4300000, 400, -20, 0.5))
        for environment in ({"PSYCHE_GUARD_POLL_SEC": "nan"},
                            {"PSYCHE_GUARD_POLL_SEC": "inf"},
                            {"PSYCHE_GUARD_POLL_SEC": "0"},
                            {"PSYCHE_GUARD_MAX_UV": "broken"},
                            {"PSYCHE_GUARD_RECHARGE_UV": "4450000"},
                            {"PSYCHE_GUARD_MIN_TEMP_DC": "400"}):
            with self.subTest(environment=environment):
                with self.assertRaises(ValueError):
                    self.module.Limits.from_environment(environment)

    def test_main_loop_keeps_guarding_after_write_and_telemetry_errors(self):
        self.sample(voltage=4460000)
        self.write_errors = [OSError(errno.EIO, "simulated first write failure")]
        sleeps = []

        def configured_guard(limits):
            self.assertEqual(limits, self.module.Limits())
            return self.guard

        def next_poll(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                (self.battery / "voltage_now").unlink()
            if len(sleeps) == 3:
                raise InterruptedError("end of simulated daemon run")

        previous_handlers = list(self.log.handlers)
        with patch.dict(self.module.os.environ, {"PSYCHE_GUARD_MAX_UV": "invalid"}, clear=True), \
                patch.object(self.module, "ChargeGuard", configured_guard), \
                patch.object(self.module.time, "sleep", next_poll), \
                patch.object(self.module.logging.handlers, "SysLogHandler",
                             return_value=logging.NullHandler()):
            try:
                with self.assertRaises(InterruptedError):
                    self.module.main()
            finally:
                for handler in self.log.handlers[:]:
                    if handler not in previous_handlers:
                        self.log.removeHandler(handler)
                        handler.close()
        self.assertEqual(sleeps, [2.0] * 3)
        self.assertEqual(self.modes_written(), ["inhibit-charge"] * 2)
        self.assertEqual(self.module.read_behaviour(self.control), "inhibit-charge")

    def test_openrc_entry_uses_the_tested_guard_for_every_desktop(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn('install -D -m 0755 "$shared/usr/local/sbin/psyche-charge-guard"',
                      build)
        service = ROOT / "services/openrc/etc/init.d/psyche-charge-guard"
        self.assertIn('install -D -m 0755 "$services/openrc/etc/init.d/psyche-charge-guard"',
                      build)
        start = build.index('install -D -m 0755 "$services/openrc/etc/init.d/psyche-charge-guard"')
        install = build[start:build.index("\n\n", start)]
        assembled = self.root / "assembled"
        subprocess.run(["bash", "-ec", 'overlays=$1; services=$2; ROOTFS=$3; ' + install,
                        "bash", str(ROOT / "nura_pmaports/rootfs"),
                        str(ROOT / "services"), str(assembled)], check=True)
        installed = assembled / "etc/init.d/psyche-charge-guard"
        self.assertEqual(installed.read_bytes(), service.read_bytes())
        self.assertEqual(installed.stat().st_mode & 0o777, 0o755)
        settings = subprocess.check_output(
            ["sh", "-c", '. "$1"; printf "%s\\n" "$command" "$supervisor" '
             '"$pidfile" "$respawn_delay" "$respawn_max" "$command_background" '
             '"$supervise_daemon_args"',
             "sh", str(service)], text=True).splitlines()
        self.assertEqual(settings, ["/usr/local/sbin/psyche-charge-guard", "supervise-daemon",
                                   "/run/psyche-charge-guard-supervisor.pid", "1", "0", "",
                                   "--respawn-delay-cap 1"])
        self.assertIn('python3 "${packages[@]}"', build)
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn('read("cat", charge_guard)', audit)
        self.assertIn('read("stat", charge_guard)', audit)


if __name__ == "__main__":
    unittest.main()
