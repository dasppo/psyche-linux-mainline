# SPDX-License-Identifier: GPL-3.0-only
"""Exercise systemd sensor initialization without contacting live services."""

from collections import Counter
import configparser
from contextlib import redirect_stderr, redirect_stdout
import importlib.machinery
import importlib.util
import io
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "services/systemd/etc/systemd/system"
HELPER = ROOT / "shared/rootfs/usr/local/sbin/psyche-sensor-init"
loader = importlib.machinery.SourceFileLoader("psyche_sensor_init", str(HELPER))
spec = importlib.util.spec_from_loader(loader.name, loader)
sensor = importlib.util.module_from_spec(spec)
loader.exec_module(sensor)


class Commands:
    def __init__(self, responses=None, timeout=None, missing=None, fail=None, occurrence=1,
                 timeout_occurrence=None):
        self.responses = responses or {}
        self.timeout = timeout
        self.timeout_occurrence = timeout_occurrence
        self.missing = missing
        self.fail = fail
        self.occurrence = occurrence
        self.clock = 0
        self.calls = []
        self.sleeps = []
        self.counts = Counter()

    def sleep(self, duration):
        self.sleeps.append(duration)
        self.clock += duration

    def run(self, arguments, **options):
        arguments = tuple(arguments)
        if arguments[0] == "systemctl":
            if arguments[1] != "--no-ask-password":
                raise AssertionError("service commands must not prompt")
            name = " ".join(arguments[2:])
            output = "active\n" if arguments[2] == "is-active" else ""
        elif arguments == sensor.POLKIT_PING:
            name, output = "polkit", "()\n"
        elif arguments == ("qrtr-lookup",):
            name, output = "qrtr", "Service Version Instance Node Port\n400 1 0 9 2\n"
        elif arguments == sensor.ACCELEROMETER_QUERY:
            name, output = "accelerometer", "(<true>,)\n"
        else:
            raise AssertionError(f"unexpected command: {arguments}")
        self.calls.append((name, options["timeout"]))
        self.counts[name] += 1
        if self.missing == name:
            raise FileNotFoundError(name)
        if self.timeout == name and (self.timeout_occurrence is None or
                                     self.counts[name] == self.timeout_occurrence):
            self.clock += options["timeout"]
            raise subprocess.TimeoutExpired(arguments, options["timeout"])
        if self.fail == name and self.counts[name] == self.occurrence:
            return subprocess.CompletedProcess(arguments, 1, "", "synthetic failure")
        status, output = self.responses.get(name, (0, output))
        return subprocess.CompletedProcess(arguments, status, output, "")


class SystemdSensors(unittest.TestCase):
    def invoke(self, **settings):
        commands = Commands(**settings)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sensor.subprocess, "run", commands.run), \
                patch.object(sensor.time, "monotonic", lambda: commands.clock), \
                patch.object(sensor.time, "sleep", commands.sleep), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            status = sensor.main()
        return commands, status, stdout.getvalue(), stderr.getvalue()

    def test_ready_sensor_runs_reset_and_discovery_in_order(self):
        commands, status, stdout, stderr = self.invoke()
        self.assertEqual(status, 0)
        self.assertEqual(stderr, "")
        self.assertIn("accelerometer are ready", stdout)
        self.assertEqual([name for name, _ in commands.calls], [
            "start hexagonrpcd-sdsp.service", "is-active hexagonrpcd-sdsp.service",
            "polkit", "qrtr", "stop iio-sensor-proxy.service",
            "restart hexagonrpcd-sdsp.service", "is-active hexagonrpcd-sdsp.service",
            "start iio-sensor-proxy.service", "accelerometer",
        ])
        self.assertEqual(commands.sleeps, [3])

    def test_polkit_failure_stops_before_sensor_query_or_reset(self):
        commands, status, _, stderr = self.invoke(responses={"polkit": (1, "")})
        self.assertEqual(status, 1)
        self.assertEqual(commands.clock, sensor.POLKIT_TIMEOUT)
        self.assertNotIn("qrtr", commands.counts)
        self.assertNotIn("stop iio-sensor-proxy.service", commands.counts)
        self.assertIn("polkit did not become ready", stderr)

    def test_sensor_core_requires_exact_service_id_and_successful_lookup(self):
        for response in ((0, "1400 1 2 3\n"), (0, "42 1 2 3\n"), (1, "400 1 2 3\n")):
            with self.subTest(response=response):
                commands, status, _, stderr = self.invoke(responses={"qrtr": response})
                self.assertEqual(status, 1)
                self.assertEqual(commands.clock, sensor.SENSOR_CORE_TIMEOUT)
                self.assertNotIn("stop iio-sensor-proxy.service", commands.counts)
                self.assertIn("Sensor Core service 400 did not become ready", stderr)

    def test_accelerometer_requires_successful_boolean_property(self):
        for response in ((0, "(<false>,)"), (0, "(<'true'>,)"),
                         (0, "expected true"), (1, "(<true>,)")):
            with self.subTest(response=response):
                commands, status, _, stderr = self.invoke(
                    responses={"accelerometer": response})
                self.assertEqual(status, 1)
                self.assertEqual(commands.clock, 3 + sensor.ACCELEROMETER_TIMEOUT)
                self.assertIn("accelerometer did not become ready", stderr)

    def test_hung_probes_respect_each_complete_deadline(self):
        for name, budget, settling in (("polkit", sensor.POLKIT_TIMEOUT, 0),
                                      ("qrtr", sensor.SENSOR_CORE_TIMEOUT, 0),
                                      ("accelerometer", sensor.ACCELEROMETER_TIMEOUT, 3)):
            with self.subTest(name=name):
                commands, status, _, _ = self.invoke(timeout=name)
                self.assertEqual(status, 1)
                self.assertEqual(commands.clock, budget + settling)
                timeouts = [limit for command, limit in commands.calls if command == name]
                self.assertTrue(all(0 < limit <= sensor.PROBE_TIMEOUT for limit in timeouts))
                self.assertLessEqual(sum(timeouts), budget)

    def test_service_failure_runs_only_required_proxy_recovery(self):
        normal, _, _, _ = self.invoke()
        restore = (f"start {sensor.PROXY}", sensor.SERVICE_TIMEOUT)
        reset = [name for name, _ in normal.calls].index(f"stop {sensor.PROXY}")
        occurrences = Counter()
        for position, (name, _limit) in enumerate(normal.calls):
            if name in ("polkit", "qrtr", "accelerometer"):
                continue
            occurrences[name] += 1
            with self.subTest(name=name, occurrence=occurrences[name]):
                commands, status, _, stderr = self.invoke(
                    fail=name, occurrence=occurrences[name])
                expected = normal.calls[:position + 1]
                if position >= reset:
                    expected += [restore]
                self.assertEqual(status, 1)
                self.assertEqual(commands.calls, expected)
                self.assertIn(f"systemctl {name} failed: synthetic failure", stderr)
                self.assertNotIn("cannot restore sensor proxy", stderr)
                self.assertNotIn("accelerometer", commands.counts)

    def test_service_timeouts_are_bounded_and_preserve_proxy_recovery(self):
        normal, _, _, _ = self.invoke()
        restore = (f"start {sensor.PROXY}", sensor.SERVICE_TIMEOUT)
        reset = [name for name, _ in normal.calls].index(f"stop {sensor.PROXY}")
        occurrences = Counter()
        for position, (name, limit) in enumerate(normal.calls):
            if name in ("polkit", "qrtr", "accelerometer"):
                continue
            occurrences[name] += 1
            with self.subTest(name=name, occurrence=occurrences[name]):
                commands, status, _, stderr = self.invoke(
                    timeout=name, timeout_occurrence=occurrences[name])
                expected = normal.calls[:position + 1]
                if position >= reset:
                    expected += [restore]
                self.assertEqual(status, 1)
                self.assertEqual(commands.clock, limit + (3 if name == restore[0] else 0))
                self.assertEqual(commands.calls, expected)
                self.assertIn(f"systemctl {name} exceeded {limit} seconds", stderr)
                self.assertNotIn("cannot restore sensor proxy", stderr)
                self.assertNotIn("accelerometer", commands.counts)

    def test_missing_stop_command_still_attempts_proxy_recovery(self):
        commands, status, _, stderr = self.invoke(missing=f"stop {sensor.PROXY}")
        self.assertEqual(status, 1)
        self.assertEqual(commands.clock, 0)
        self.assertEqual(commands.calls[-2:], [
            (f"stop {sensor.PROXY}", sensor.SERVICE_TIMEOUT),
            (f"start {sensor.PROXY}", sensor.SERVICE_TIMEOUT),
        ])
        self.assertIn("cannot execute systemctl", stderr)
        self.assertNotIn(f"restart {sensor.SDSP}", commands.counts)
        self.assertNotIn("accelerometer", commands.counts)

    def test_proxy_recovery_failure_does_not_replace_original_error(self):
        restore = f"start {sensor.PROXY}"
        for settings in ({"responses": {restore: (1, "")}},
                         {"timeout": restore}, {"missing": restore}):
            with self.subTest(settings=settings):
                commands, status, stdout, stderr = self.invoke(
                    fail=f"restart {sensor.SDSP}", **settings)
                self.assertEqual(status, 1)
                self.assertEqual(stdout, "")
                self.assertEqual(commands.calls[-2:], [
                    (f"restart {sensor.SDSP}", sensor.SERVICE_TIMEOUT),
                    (restore, sensor.SERVICE_TIMEOUT),
                ])
                self.assertEqual(commands.counts[restore], 1)
                self.assertIn("cannot restore sensor proxy", stderr)
                self.assertEqual(stderr.splitlines()[-1],
                                 f"psyche-sensor-init: systemctl restart {sensor.SDSP} "
                                 "failed: synthetic failure")
                self.assertLessEqual(commands.clock, sensor.SERVICE_TIMEOUT)
                self.assertNotIn("accelerometer", commands.counts)

    def test_failed_proxy_start_is_retried_only_once(self):
        restore = f"start {sensor.PROXY}"
        for settings in ({"responses": {restore: (1, "")}},
                         {"timeout": restore}, {"missing": restore}):
            with self.subTest(settings=settings):
                commands, status, _, stderr = self.invoke(**settings)
                self.assertEqual(status, 1)
                self.assertEqual(commands.calls[-2:], [(restore, sensor.SERVICE_TIMEOUT)] * 2)
                self.assertEqual(commands.counts[restore], 2)
                self.assertIn("cannot restore sensor proxy", stderr)
                self.assertLessEqual(commands.clock, 3 + 2 * sensor.SERVICE_TIMEOUT)
                self.assertNotIn("accelerometer", commands.counts)

    def test_missing_command_fails_without_waiting(self):
        commands, status, _, stderr = self.invoke(missing="qrtr")
        self.assertEqual(status, 1)
        self.assertEqual(commands.clock, 0)
        self.assertIn("cannot execute qrtr-lookup", stderr)
        self.assertNotIn("stop iio-sensor-proxy.service", commands.counts)

    def test_units_allow_synchronous_control_and_match_registry_layouts(self):
        init = configparser.ConfigParser(strict=False, interpolation=None)
        init.read(UNITS / "psyche-sensor-init.service")
        sdsp = configparser.ConfigParser(strict=False, interpolation=None)
        sdsp.read(UNITS / "hexagonrpcd-sdsp.service")
        managed = {sensor.SDSP, sensor.PROXY}
        for ordering in ("After", "Before"):
            self.assertFalse(managed.intersection(init["Unit"].get(ordering, "").split()))
        self.assertIn("display-manager.service", init["Unit"]["Before"].split())
        self.assertNotIn("polkit.service", init["Unit"]["After"].split())
        self.assertNotIn("psyche-sensor-init.service", sdsp["Unit"].get("After", ""))
        self.assertEqual(sdsp["Service"]["User"], "fastrpc")
        self.assertEqual(sdsp["Service"]["Group"], "fastrpc")
        firmware = "/usr/share/qcom/sm8250/xiaomi/psyche"
        self.assertIn(f"-R {firmware}", sdsp["Service"]["ExecStart"])
        self.assertEqual(sdsp["Service"]["ProtectSystem"], "strict")
        self.assertEqual(set(sdsp["Service"]["ReadWritePaths"].split()), {
            f"-{firmware}/sensors/persist", f"-{firmware}/sensors/registry",
        })
        commands, _, _, _ = self.invoke()
        service_budget = sum(limit for name, limit in commands.calls
                             if name not in ("polkit", "qrtr", "accelerometer"))
        maximum = (service_budget + sensor.POLKIT_TIMEOUT + sensor.SENSOR_CORE_TIMEOUT
                   + 3 + sensor.ACCELEROMETER_TIMEOUT)
        self.assertLess(maximum, int(init["Service"]["TimeoutStartSec"]))
        self.assertTrue(HELPER.stat().st_mode & 0o111)


if __name__ == "__main__":
    unittest.main()
