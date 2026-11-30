# SPDX-License-Identifier: GPL-3.0-only
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
KEYD = ROOT / "nura_pmaports/rootfs/input/usr/local/sbin/psyche-keyd"


def load_keyd():
    import sys
    import types

    name = "psyche_keyd_test"
    module = types.ModuleType(name)
    module.__file__ = str(KEYD)
    sys.modules[name] = module
    exec(compile(KEYD.read_text(), str(KEYD), "exec"), module.__dict__)
    return module.__dict__


class HardwareKeyContract(unittest.TestCase):
    def test_three_keys_are_wired_and_wake_the_system(self):
        dts = (ROOT / "kernel/dts/sm8250-xiaomi-psyche.dts").read_text()
        self.assertEqual(dts.count("wakeup-source;"), 2)
        self.assertIn("linux,code = <KEY_VOLUMEUP>;", dts)
        self.assertIn("linux,code = <KEY_VOLUMEDOWN>;", dts)
        self.assertIn("linux,code = <KEY_POWER>;", dts)
        self.assertIn("vol_up_n: vol-up-n-state", dts)
        self.assertIn("pinctrl-0 = <&vol_up_n>;", dts)

    def test_key_daemon_duration_and_volume_safety(self):
        keyd = load_keyd()
        self.assertEqual(keyd["classify_power"](1.999, 2000), "short")
        self.assertEqual(keyd["classify_power"](2.000, 2000), "long")
        self.assertEqual(keyd["scale_volume"](673, 673, 5), 673)
        self.assertEqual(keyd["scale_volume"](0, 673, -5), 0)
        self.assertLessEqual(keyd["scale_volume"](600, 673, 5), 673)
        self.assertEqual(keyd["parse_amixer_values"](": values=673,673"), 673)
        self.assertEqual(keyd["parse_amixer_control_id"](
            "numid=1,iface=MIXER,name='SPK Digital PCM Volume'",
            "SPK Digital PCM Volume"), 1)
        config = keyd["parse_config"](
            "long_press_ms=2500\nvolume_step_percent=4\n"
            "power_long_command=/sbin/poweroff\nsession_lock_command=\n"
        )
        self.assertEqual(config["long_press_ms"], 2500)
        self.assertEqual(config["volume_step_percent"], 4)

    def test_key_daemon_is_installed_and_enabled(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        service = (ROOT / "nura_pmaports/rootfs/input/etc/init.d/psyche-keyd").read_text()
        keyd = KEYD.read_text()
        self.assertIn("psyche-keyd", build)
        self.assertIn("enable_svc default", build)
        self.assertIn("command_background=true", service)
        self.assertIn('pidfile="/run/psyche-keyd.pid"', service)
        self.assertIn("EVIOCGRAB", keyd)
        self.assertIn("SAFE_ALSA_CONTROLS", keyd)
        self.assertIn("session_lock_command", keyd)
        self.assertIn("cset", keyd)
        self.assertIn("fb0/blank", keyd)
        self.assertNotIn('"sget"', keyd)
        self.assertNotIn('"sset"', keyd)
        self.assertNotIn("shell=True", keyd)


if __name__ == "__main__":
    unittest.main()
