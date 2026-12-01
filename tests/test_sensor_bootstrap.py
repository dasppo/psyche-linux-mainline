# SPDX-License-Identifier: GPL-3.0-only
import json
import re
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SENSOR_ROOT = ROOT / "nura_pmaports/rootfs/sensors"


class SensorBootstrap(unittest.TestCase):
    def test_bootstrap_waits_for_sensor_core_and_restarts_fastrpc(self):
        service = (SENSOR_ROOT / "etc/init.d/psyche-sensor-init").read_text()
        self.assertIn("need dbus elogind polkit hexagonrpcd-sdsp", service)
        self.assertIn("before display-manager", service)
        self.assertIn("qrtr-lookup", service)
        self.assertIn("$1 == 400", service)
        self.assertIn("rc-service hexagonrpcd-sdsp restart", service)
        self.assertIn("rc-service iio-sensor-proxy start", service)
        self.assertIn("HasAccelerometer", service)
        self.assertIn("polkit_ready=1", service)
        self.assertIn("sensor_core_ready=1", service)
        self.assertIn("accel_ready=1", service)
        self.assertNotIn('"$i" -ge', service)
        subprocess.run(["sh", "-n", str(SENSOR_ROOT / "etc/init.d/psyche-sensor-init")], check=True)

    def test_fastrpc_devices_are_tagged_for_the_ssc_accelerometer(self):
        rule = (SENSOR_ROOT / "usr/lib/udev/rules.d/99-psyche-sensor.rules").read_text()
        self.assertIn('KERNEL=="fastrpc-adsp*"', rule)
        self.assertIn('KERNEL=="fastrpc-sdsp*"', rule)
        self.assertEqual(rule.count('ENV{IIO_SENSOR_PROXY_TYPE}+=" ssc-accel"'), 2)

    def test_mount_matrix_matches_all_four_panel_edges(self):
        rule = (SENSOR_ROOT / "usr/lib/udev/rules.d/99-psyche-sensor.rules").read_text()
        matrices = re.findall(r'ENV\{ACCEL_MOUNT_MATRIX\}="([^"]+)"', rule)
        self.assertEqual(len(matrices), 2)
        self.assertEqual(matrices[0], matrices[1])
        # Ideal libssc vectors for the four upright poses. iio-sensor-proxy
        # calls -Y normal, +X left-up, +Y bottom-up and -X right-up.
        poses = (
            ("port-down / normal", (0, 1, 0), (0, -1, 0)),
            ("port-left / left-up", (-1, 0, 0), (1, 0, 0)),
            ("port-up / bottom-up", (0, -1, 0), (0, 1, 0)),
            ("port-right / right-up", (1, 0, 0), (-1, 0, 0)),
            ("face-up", (0, 0, 1), (0, 0, 1)),
        )
        for value in matrices:
            matrix = [tuple(map(float, row.split(","))) for row in value.split(";")]
            self.assertEqual(tuple(map(len, matrix)), (3, 3, 3))
            for name, raw, expected in poses:
                with self.subTest(matrix=value, pose=name):
                    corrected = tuple(sum(a * b for a, b in zip(row, raw)) for row in matrix)
                    self.assertEqual(corrected, expected)


    def test_polkit_service_prepares_its_runtime_directories(self):
        service = (SENSOR_ROOT / "etc/init.d/polkit").read_text()
        self.assertIn("need dbus elogind", service)
        self.assertIn("polkitd:polkitd -m0755 /run/polkit-1", service)
        self.assertIn("root:polkitd -m0750 /etc/polkit-1/rules.d", service)
        subprocess.run(["sh", "-n", str(SENSOR_ROOT / "etc/init.d/polkit")], check=True)

    def test_kde_defaults_dsi_to_automatic_rotation(self):
        config = json.loads((ROOT / "nura_pmaports/rootfs/desktops/kde/kwinoutputconfig.json").read_text())
        outputs = next(item["data"] for item in config if item["name"] == "outputs")
        self.assertEqual(outputs, [{"connectorName": "DSI-1", "autoRotation": "Always"}])

    def test_build_installs_and_enables_the_sensor_bootstrap(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        for token in (
            "polkit-elogind polkit-openrc",
            "sensors/etc/init.d/polkit",
            "sensors/etc/init.d/psyche-sensor-init",
            "99-psyche-sensor.rules",
            "desktops/kde/kwinoutputconfig.json",
            "psyche-sensor-init wpa_supplicant",
        ):
            self.assertIn(token, build)


if __name__ == "__main__":
    unittest.main()
