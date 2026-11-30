# SPDX-License-Identifier: GPL-3.0-only
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from install_modem_quarantine import install


class ModemQuarantine(unittest.TestCase):
    def test_deferred_services_do_not_autostart(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / ".rootfs.test" / "rootfs"
            root.mkdir(parents=True)
            (root / "etc/apk").mkdir(parents=True)
            service_dir = root / "etc/runlevels/default"
            service_dir.mkdir(parents=True)
            for name in ("modemmanager", "rmtfs", "81voltd", "q6voiced",
                         "msm-modem-uim-selection", "msm-modem-wwan-port", "sshd"):
                target = root / f"etc/init.d/{name}"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("#!/sbin/openrc-run\n")
                (service_dir / name).symlink_to(f"/etc/init.d/{name}")
            dbus = root / "usr/share/dbus-1/system-services/org.freedesktop.ModemManager1.service"
            dbus.parent.mkdir(parents=True)
            dbus.write_text("[D-BUS Service]\n")
            install(root)
            self.assertEqual({item.name for item in service_dir.iterdir()}, {"sshd"})
            self.assertFalse(dbus.exists())
            self.assertTrue((root / "etc/psyche-modem/org.freedesktop.ModemManager1.service.disabled").is_file())
            self.assertTrue((root / "etc/psyche-modem/policy.json").is_file())


if __name__ == "__main__":
    unittest.main()
