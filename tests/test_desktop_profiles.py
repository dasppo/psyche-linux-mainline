# SPDX-License-Identifier: GPL-3.0-only
import json
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import desktop_profile


class DesktopProfiles(unittest.TestCase):
    def test_default_and_supported_profiles(self):
        self.assertEqual(desktop_profile.DEFAULT_DESKTOP, "kde")
        self.assertEqual(tuple(desktop_profile.PROFILES), ("kde", "xfce", "gnome"))

    def test_profiles_are_complete_and_use_expected_display_managers(self):
        expected = {
            "kde": ("plasma-desktop-meta", "sddm", "plasma.desktop"),
            "xfce": ("xfce4", "lightdm", "xfce.desktop"),
            "gnome": ("gnome", "gdm", "gnome.desktop"),
        }
        for name, (package, manager, session) in expected.items():
            with self.subTest(desktop=name):
                manifest = desktop_profile.manifest(name)
                self.assertIn(package, manifest["packages"])
                self.assertEqual(manifest["display_manager"], manager)
                self.assertEqual(manifest["session"], session)
                self.assertIn(manager, manifest["services"])
                self.assertGreater(int(manifest["rootfs_size"].removesuffix("M")), 2560)
        self.assertIn("plasma-keyboard", desktop_profile.packages("kde"))

    def test_manifest_is_deterministic_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            first = Path(temporary) / "first.json"
            second = Path(temporary) / "second.json"
            first.write_text(json.dumps(desktop_profile.manifest("kde"), indent=2, sort_keys=True) + "\n")
            second.write_text(json.dumps(desktop_profile.manifest("kde"), indent=2, sort_keys=True) + "\n")
            self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_profiles_create_display_manager_accounts(self):
        expected = {
            "kde": ("sddm", 105, "sddm", 105, "video", 27),
            "xfce": ("lightdm", 106, "lightdm", 106, "lightdm", 106),
            "gnome": ("gdm", 32, "gdm", 32, "gdm", 32),
        }
        for desktop, values in expected.items():
            with self.subTest(desktop=desktop):
                account = desktop_profile.daemon_account(desktop)
                self.assertEqual((account["user"], account["uid"], account["group"],
                                  account["gid"], account["primary_group"],
                                  account["primary_gid"]), values)
                self.assertEqual(desktop_profile.manifest(desktop)["daemon_account"], account)

    def test_sddm_service_runs_in_background_without_incorrect_start_post_wait(self):
        service = (ROOT / "nura_pmaports/rootfs/desktops/kde/sddm.initd").read_text()
        self.assertIn("command_background=true", service)
        self.assertIn("pidfile=/run/sddm.pid", service)
        self.assertNotIn("start_post", service)
        self.assertNotIn("ewaitfile", service)

    def test_kde_selects_the_plasma_wayland_virtual_keyboard(self):
        config = (ROOT / "nura_pmaports/rootfs/desktops/kde/kwinrc").read_text()
        self.assertIn("InputMethod=/usr/share/applications/org.kde.plasma.keyboard.desktop", config)
        self.assertIn("VirtualKeyboardEnabled=true", config)
        self.assertIn("DoubleTapWakeup=false", config)
        environment = (ROOT / "nura_pmaports/rootfs/desktops/kde/plasma-workspace-env/10-psyche-virtual-keyboard.sh").read_text()
        self.assertIn("KWIN_IM_SHOW_ALWAYS=1", environment)

    def test_kde_disables_unverified_idle_power_and_lock_paths(self):
        powerdevil = (ROOT / "nura_pmaports/rootfs/desktops/kde/powerdevilrc").read_text()
        locker = (ROOT / "nura_pmaports/rootfs/desktops/kde/kscreenlockerrc").read_text()
        for profile in ("AC", "Battery", "LowBattery"):
            self.assertIn(f"[{profile}][Display]", powerdevil)
            self.assertIn(f"[{profile}][SuspendAndShutdown]", powerdevil)
        for setting in ("DimDisplayWhenIdle=false", "TurnOffDisplayWhenIdle=false",
                        "AutoSuspendAction=0", "PowerButtonAction=0"):
            self.assertIn(setting, powerdevil)
        for setting in ("Autolock=false", "Lock=false", "LockOnResume=false",
                        "LockOnStart=false"):
            self.assertIn(setting, locker)

    def test_rootfs_and_workflow_use_profile_contract(self):
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        assemble = (ROOT / "tools/assemble_mainline.sh").read_text()
        makefile = (ROOT / "Makefile").read_text()
        workflow = (ROOT / ".github/workflows/rootfs-profile.yml").read_text()
        self.assertIn('${DESKTOP:-${PSYCHE_DESKTOP:-kde}}', build)
        self.assertIn('desktop_profile.py" packages', build)
        self.assertIn('desktop_profile.py" services', build)
        self.assertIn('desktop_profile.py" account', build)
        self.assertIn('desktops/kde/sddm.initd', build)
        self.assertIn('desktops/kde/kwinrc', build)
        self.assertIn('desktops/kde/powerdevilrc', build)
        self.assertIn('desktops/kde/kscreenlockerrc', build)
        self.assertIn('desktops/kde/plasma-workspace-env/10-psyche-virtual-keyboard.sh', build)
        self.assertIn('psyche-desktop-profile.json', build)
        self.assertIn('expected_manifest = desktop_profile.manifest', audit)
        self.assertIn('userspace.commit', assemble)
        self.assertIn('desktop-profile.json', assemble)
        self.assertIn('DESKTOP ?= kde', makefile)
        self.assertIn('default: kde', workflow)
        for name in desktop_profile.PROFILES:
            self.assertIn(f'          - {name}', workflow)


if __name__ == "__main__":
    unittest.main()
