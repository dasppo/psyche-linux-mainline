# SPDX-License-Identifier: GPL-3.0-only
"""Run sensor service hooks with synthetic commands and no live services."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SERVICES = ROOT / "nura_pmaports/rootfs/sensors/etc/init.d"
SHELLS = [("sh",), ("bash",)]
if shutil.which("busybox"):
    SHELLS.append(("busybox", "ash"))
HARNESS = r'''
event() { printf '%s\n' "$*" >> "$EVENTS"; }
ebegin() { :; }
eend() { event "end $1"; }
logger() { :; }
sleep() { :; }
gdbus() {
    case "$*" in
        "call --system --dest org.freedesktop.PolicyKit1 --object-path /org/freedesktop/PolicyKit1/Authority --method org.freedesktop.DBus.Peer.Ping")
            event polkit-query
            return "${POLKIT_RC:-0}" ;;
        "call --system --dest net.hadess.SensorProxy --object-path /net/hadess/SensorProxy --method org.freedesktop.DBus.Properties.Get net.hadess.SensorProxy HasAccelerometer")
            event accel-query
            printf '%s\n' "$ACCEL_OUTPUT"
            return "${ACCEL_RC:-0}" ;;
        *) return 99 ;;
    esac
}
checkpath() {
    checks=$((checks + 1))
    event "checkpath $checks"
    [ "$checks" != "${FAIL_CHECK:-0}" ]
}
checks=0
. "$1"
"$2"
'''


class SensorBootstrapRuntime(unittest.TestCase):
    def run_hook(self, shell, service="psyche-sensor-init", hook="start", **settings):
        with tempfile.TemporaryDirectory() as directory:
            events = Path(directory) / "events"
            commands = {
                "qrtr-lookup": ('printf "qrtr-query\\n" >> "$EVENTS"\n'
                                'printf "%s\\n" "$QRTR_OUTPUT"\n'
                                'exit "${QRTR_RC:-0}"\n'),
                "rc-service": ('printf "service %s\\n" "$*" >> "$EVENTS"\n'
                               'if [ "$1" = --ifstarted ]; then\n'
                               '    shift\n'
                               '    [ "${PROXY_STARTED:-1}" = 1 ] || exit 0\n'
                               'fi\n'
                               '[ "$*" != "${FAIL_SERVICE:-}" ]\n'),
            }
            for name, body in commands.items():
                command = Path(directory) / name
                command.write_text("#!/bin/sh\n" + body)
                command.chmod(0o755)
            result = subprocess.run(
                [*shell, "-c", HARNESS, "sensor-test", str(SERVICES / service), hook],
                env={**os.environ, "PATH": directory + os.pathsep + os.environ["PATH"],
                     "EVENTS": str(events), "QRTR_OUTPUT": "400 1 2 3",
                     "ACCEL_OUTPUT": "(<true>,)", "POLKIT_RC": "0", "QRTR_RC": "0",
                     "ACCEL_RC": "0", "FAIL_SERVICE": "", "FAIL_CHECK": "0", **settings},
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(result.stderr, "")
            return result.returncode, events.read_text().splitlines()

    def test_ready_sensor_starts_services_in_order(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                status, events = self.run_hook(shell)
                self.assertEqual(status, 0)
                self.assertEqual(events, ["polkit-query", "qrtr-query",
                                          "service --ifstarted iio-sensor-proxy stop",
                                          "service hexagonrpcd-sdsp restart",
                                          "service iio-sensor-proxy start",
                                          "accel-query", "end 0"])

    def test_missing_or_failed_sensor_core_query_never_starts_proxy(self):
        cases = ({"QRTR_OUTPUT": "42 1 2 3"}, {"QRTR_RC": "1"})
        for shell in SHELLS:
            for case in cases:
                with self.subTest(shell=shell, case=case):
                    status, events = self.run_hook(shell, **case)
                    self.assertEqual(status, 1)
                    self.assertEqual(events.count("qrtr-query"), 30)
                    self.assertFalse(any(e.startswith("service ") for e in events))
                    self.assertEqual(events[-1], "end 1")

    def test_accelerometer_requires_successful_boolean_readback(self):
        cases = ({"ACCEL_RC": "1"}, {"ACCEL_OUTPUT": "(<false>,)"},
                 {"ACCEL_OUTPUT": "error: expected true"},
                 {"ACCEL_OUTPUT": "(<'true'>,)"}, {"ACCEL_OUTPUT": ""})
        for shell in SHELLS:
            for case in cases:
                with self.subTest(shell=shell, case=case):
                    status, events = self.run_hook(shell, **case)
                    self.assertEqual(status, 1)
                    self.assertEqual(events.count("accel-query"), 20)
                    self.assertEqual(events[-1], "end 1")

    def test_dependency_or_start_failure_is_not_hidden_by_ready_accelerometer(self):
        cases = ({"POLKIT_RC": "1"},
                 {"FAIL_SERVICE": "hexagonrpcd-sdsp restart"},
                 {"FAIL_SERVICE": "iio-sensor-proxy start"})
        for shell in SHELLS:
            for case in cases:
                with self.subTest(shell=shell, case=case):
                    status, events = self.run_hook(shell, **case)
                    self.assertEqual(status, 1)
                    self.assertEqual(events[-1], "end 1")

    def test_stopping_absent_proxy_does_not_prevent_start(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                status, events = self.run_hook(shell, PROXY_STARTED="0",
                                               FAIL_SERVICE="iio-sensor-proxy stop")
                self.assertEqual(status, 0)
                self.assertIn("service iio-sensor-proxy start", events)

    def test_running_proxy_stop_failure_prevents_fastrpc_restart(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                status, events = self.run_hook(shell, FAIL_SERVICE="iio-sensor-proxy stop")
                self.assertEqual(status, 1)
                self.assertNotIn("service hexagonrpcd-sdsp restart", events)
                self.assertNotIn("service iio-sensor-proxy start", events)
                self.assertNotIn("accel-query", events)
                self.assertEqual(events[-1], "end 1")

    def test_polkit_directory_failure_stops_preparation(self):
        for shell in SHELLS:
            for failed in range(5):
                with self.subTest(shell=shell, failed=failed):
                    status, events = self.run_hook(shell, "polkit", "start_pre",
                                                   FAIL_CHECK=str(failed))
                    self.assertEqual(status, int(failed != 0))
                    self.assertEqual(events, [f"checkpath {i}" for i in range(1, (failed or 4) + 1)])


if __name__ == "__main__":
    unittest.main()
