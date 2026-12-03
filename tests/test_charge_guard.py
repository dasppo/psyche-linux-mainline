# SPDX-License-Identifier: GPL-3.0-only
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
GUARD = ROOT / "nura_pmaports/rootfs/power/usr/local/sbin/psyche-charge-guard"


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
        self.module = load_guard()
        self.guard = self.module.ChargeGuard(self.root)
        self.writes = []
        self.write_errors = []
        self.ignored_writes = 0
        self.raw_write = Path.write_text
        self.raw_read = Path.read_text

        def write_control(path, data, *args, **kwargs):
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
        self.guard = self.module.ChargeGuard(self.root)
        self.guard.poll()
        self.assertEqual(self.writes, [])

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
        self.assertIn('install -D -m 0755 "$overlays/power/usr/local/sbin/psyche-charge-guard"',
                      build)
        service = ROOT / "nura_pmaports/rootfs/power/etc/init.d/psyche-charge-guard"
        self.assertIn('install -D -m 0755 "$overlays/power/etc/init.d/psyche-charge-guard"',
                      build)
        start = build.index('install -D -m 0755 "$overlays/power/etc/init.d/psyche-charge-guard"')
        install = build[start:build.index("\n\n", start)]
        assembled = self.root / "assembled"
        subprocess.run(["bash", "-ec", 'overlays=$1; ROOTFS=$2; ' + install, "bash",
                        str(ROOT / "nura_pmaports/rootfs"), str(assembled)], check=True)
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
