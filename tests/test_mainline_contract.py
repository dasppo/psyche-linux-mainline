# SPDX-License-Identifier: GPL-3.0-only
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from audit_mainline_rootfs import ROOTFS_PATH
from check_kernel_config import settings
from rootfs_hardware import REQUIRED_FILES
from stage_mainline_kernel import PATCHES
from verify_kernel_bundle import TOP, file_digest, verify_manifest


class MainlineContract(unittest.TestCase):
    def test_only_one_board_and_config(self):
        self.assertEqual([p.name for p in (ROOT / "kernel/dts").glob("*.dts")], ["sm8250-xiaomi-psyche.dts"])
        self.assertEqual(sorted(p.name for p in (ROOT / "kernel/configs").glob("*.fragment")),
                         ["cmdline.fragment", "psyche-diag.fragment", "psyche.fragment"])
        makefile = (ROOT / "Makefile").read_text()
        self.assertEqual(makefile.count('$(KBUILD) Image modules'), 1)
        self.assertEqual(set(PATCHES), {path.name for path in (ROOT / "kernel/patches").glob("*.patch")})

    def test_dsi_runtime_commands_preserve_link_clocks(self):
        name = "0011-drm-msm-dsi-stabilize-link-clocks.patch"
        self.assertIn(name, PATCHES)
        patch = (ROOT / "kernel/patches" / name).read_text()
        self.assertIn("+++ b/drivers/gpu/drm/msm/dsi/dsi_host.c", patch)
        added = [line[1:].strip() for line in patch.splitlines()
                 if line.startswith("+") and not line.startswith("+++")]
        self.assertIn("rounded_byte_clk_rate = clk_round_rate(msm_host->byte_clk,", added)
        self.assertIn("msm_host->byte_clk_rate = rounded_byte_clk_rate;", added)
        self.assertIn("byte_intf_clk_rate = msm_host->byte_clk_rate;", added)
        self.assertIn("byte_intf_clk_rate /= 2;", added)
        drop_vote = "dev_pm_opp_set_rate(&msm_host->pdev->dev, 0);"
        self.assertIn("-\t" + drop_vote, patch.splitlines())
        self.assertNotIn(drop_vote, added)

    def test_joint_audio_sensor_camera_and_pcie_config(self):
        config = settings(ROOT / "kernel/configs/psyche.fragment")
        for symbol in ("SND_SOC_SM8250", "SND_SOC_CS35L41_I2C", "QCOM_PD_MAPPER", "QCOM_FASTRPC", "VIDEO_QCOM_CAMSS",
                       "VIDEO_IMX766", "VIDEO_OV32B40", "VIDEO_OV13B10", "VIDEO_S5K5E9", "MHI_BUS_PCI_GENERIC"):
            with self.subTest(symbol=symbol):
                self.assertEqual(config[f"CONFIG_{symbol}"], "m")

    def test_speaker_pcm_format_policy_is_installed_and_audited(self):
        name = "52-psyche-speaker-format.conf"
        config = (ROOT / "nura_pmaports/audio" / name).read_text()
        self.assertIn('node.name = "alsa_output.platform-sound.HiFi__Speaker__sink"', config)
        self.assertIn('audio.format = "S16LE"', config)
        self.assertNotIn("~alsa_output", config)
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn(f'"$root/nura_pmaports/audio/{name}"', build)
        self.assertIn(f'"$rootfs/etc/wireplumber/wireplumber.conf.d/{name}"', build)
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn(f'read("cat", "/etc/wireplumber/wireplumber.conf.d/{name}")', audit)
        self.assertIn(f'(ROOT / "nura_pmaports/audio/{name}").read_bytes()', audit)

    def test_camera_dma_heap_access_is_scoped_installed_and_audited(self):
        name = "70-psyche-camera-dma.rules"
        source = f"nura_pmaports/rootfs/camera/usr/lib/udev/rules.d/{name}"
        rules = [line for line in (ROOT / source).read_text().splitlines()
                 if line.strip() and not line.startswith("#")]
        self.assertEqual(len(rules), 1)
        fields = re.findall(r'(\w+)(==|=)"([^"]+)"', rules[0])
        self.assertEqual(fields, [
            ("ACTION", "==", "add|change"),
            ("SUBSYSTEM", "==", "dma_heap"),
            ("KERNEL", "==", "system"),
            ("GROUP", "=", "video"),
            ("MODE", "=", "0660"),
        ])
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn(f'"$overlays/camera/usr/lib/udev/rules.d/{name}"', build)
        self.assertIn(f'"$rootfs/etc/udev/rules.d/{name}"', build)
        audit = (ROOT / "tools/audit_mainline_rootfs.py").read_text()
        self.assertIn(f'camera_rule = "/etc/udev/rules.d/{name}"', audit)
        self.assertIn(f'(ROOT / "{source}").read_bytes()', audit)
        self.assertIn('read("stat", camera_rule)', audit)

    def test_initramfs_and_modem_policy_use_same_image(self):
        policy = json.loads((ROOT / "nura_pmaports/rootfs/modem/etc/psyche-modem/policy.json").read_text())
        init = (ROOT / "kernel/initramfs/init").read_text()
        self.assertEqual(policy, {
            "mhi_autoload": False,
            "modemmanager_autostart": False,
            "ims_autostart": False,
            "rootfs_image": ROOTFS_PATH,
        })
        self.assertIn(f'rootfs_relative={ROOTFS_PATH}', init)
        self.assertIn('resolve_rootfs_image /etc/psyche-rootfs-path /mnt/userdata', init)
        build = (ROOT / "tools/build_mainline_initramfs.sh").read_text()
        self.assertIn(f'rootfs_path={ROOTFS_PATH}', build)
        self.assertIn('"$staging/etc/psyche-rootfs-path"', build)
        self.assertIn('PARTNAME=userdata', init)
        self.assertIn("chroot /newroot /bin/sh -c 'cat /etc/psyche-kernel-build-id", init)
        # Rootfs metadata must be read through the new root, not by walking
        # /newroot paths from the initramfs root where absolute symlinks differ.
        self.assertNotIn('/newroot/lib/modules', init)
        self.assertNotIn('.img.new', init)

    def test_hardware_overlay_excludes_modem_boot_firmware(self):
        self.assertNotIn("lib/firmware/qcom/sdx55m/sbl1.mbn", REQUIRED_FILES)

    def test_ims_and_voice_tools_are_installed_but_quarantined(self):
        cached = (ROOT / "nura_pmaports/rootfs/modem/cached-packages.txt").read_text().splitlines()
        self.assertTrue({"rmtfs-1.3-r0.apk", "rmtfs-openrc-1.3-r0.apk",
                         "81voltd-1.2.0-r0.apk", "81voltd-openrc-1.2.0-r0.apk",
                         "q6voiced-0.2.1-r0.apk", "q6voiced-openrc-0.2.1-r0.apk",
                         "msm-modem-uim-selection-13-r1.apk",
                         "msm-modem-uim-selection-openrc-13-r1.apk",
                         "msm-modem-wwan-port-13-r1.apk",
                         "msm-modem-wwan-port-openrc-13-r1.apk"} <= set(cached))
        build = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn("cached-packages.txt", build)
        self.assertIn('"${cached_packages[@]}"', build)
        quarantine = (ROOT / "tools/install_modem_quarantine.py").read_text()
        for service in ("rmtfs", "81voltd", "q6voiced",
                        "msm-modem-uim-selection", "msm-modem-wwan-port"):
            self.assertIn(f'"{service}"', quarantine)

    def test_mhi_debug_is_diagnostic_only(self):
        base = settings(ROOT / "kernel/configs/psyche.fragment")
        diag = settings(ROOT / "kernel/configs/psyche-diag.fragment")
        self.assertEqual(base["CONFIG_MHI_BUS_DEBUG"], "n")
        self.assertEqual(diag["CONFIG_MHI_BUS_DEBUG"], "y")
        merged = dict(base)
        merged.update(diag)
        self.assertEqual(merged["CONFIG_MHI_BUS_DEBUG"], "y")

    def test_mhi_startup_tracing_is_opt_in_and_read_only(self):
        name = "0009-mhi-diagnostic-tracing.patch"
        stage = (ROOT / "tools/stage_mainline_kernel.py").read_text()
        patch = (ROOT / "kernel/patches" / name).read_text()
        added = "\n".join(line[1:] for line in patch.splitlines()
                           if line.startswith("+") and not line.startswith("+++"))
        self.assertIn(f'"{name}"', stage)
        self.assertIn("IS_ENABLED(CONFIG_MHI_BUS_DEBUG)", added)
        for marker in ("mhi-diag: msi ack", "mhi-diag: ctrl event", "mhi-diag: queue transition"):
            self.assertIn(marker, added)
        self.assertNotRegex(added, r"\b(?:mhi_write_reg|mhi_set_mhi_state|mhi_ring_er_db)\s*\(")

    def test_mhi_refined_startup_diagnostics_are_gated(self):
        name = "0010-mhi-refined-startup-diagnostics.patch"
        stage = (ROOT / "tools/stage_mainline_kernel.py").read_text()
        patch = (ROOT / "kernel/patches" / name).read_text()
        added = "\n".join(line[1:] for line in patch.splitlines()
                           if line.startswith("+") and not line.startswith("+++"))
        self.assertIn(f'"{name}"', stage)
        self.assertIn("IS_ENABLED(CONFIG_MHI_BUS_DEBUG)", added)
        for marker in ("MHI_DIAG_PCIE_DEVICE", "msi init enter",
                       "msi init done", "qcom pcie device=",
                       "ready event ring", "post-M0 ring", "client=%d"):
            self.assertIn(marker, added)
        self.assertNotRegex(added, r"\b(?:writel|mhi_write_reg|mhi_set_mhi_state|mhi_ring_er_db)\s*\(")

    def test_mhi_diagnostics_report_the_selected_transition_and_u32_pending(self):
        name = "0024-mhi-report-selected-ee-transition.patch"
        self.assertGreater(PATCHES.index(name), PATCHES.index("0010-mhi-refined-startup-diagnostics.patch"))
        lines = (ROOT / "kernel/patches" / name).read_text().splitlines()
        before, after = ("\n".join(line[1:] for line in lines if line.startswith((" ", sign))
                                   and not line.startswith(sign * 3)) for sign in ("-", "+"))
        marker = "mhi-diag: ee event"
        self.assertEqual(before.count(marker), 1)
        self.assertEqual(after.count(marker), 1)
        self.assertLess(before.index(marker), before.index("switch (event)"))
        self.assertLess(after.index("Unhandled EE event"), after.index(marker))
        self.assertLess(after.index(marker), after.index("if (st != DEV_ST_TRANSITION_MAX)"))
        self.assertIn('st == DEV_ST_TRANSITION_MAX ? "none" :', after)
        self.assertIn("TO_DEV_STATE_TRANS_STR(st)", after)
        self.assertRegex(after, r'if \(IS_ENABLED\(CONFIG_MHI_BUS_DEBUG\)\)\s+dev_info\(dev, "mhi-diag: ee event')
        self.assertIn("msi dispatch done ctrl=%u pending=%#x", after)
        self.assertIn("dw_pcie_readl_dbi(pci,", after)
        self.assertNotIn("pending=%#lx", after)
        added = [line[1:] for line in lines if line.startswith("+") and not line.startswith("+++")]
        removed = [line[1:] for line in lines if line.startswith("-") and not line.startswith("---")]
        self.assertEqual(added, [line.replace("pending=%#lx", "pending=%#x") for line in removed])

    def test_mhi_startup_control_head_sampling(self):
        name = "0025-mhi-sample-startup-control-head.patch"
        self.assertGreater(PATCHES.index(name), PATCHES.index("0010-mhi-refined-startup-diagnostics.patch"))
        patch = (ROOT / "kernel/patches" / name).read_text()
        after = "\n".join(line[1:] for line in patch.splitlines()
                          if line.startswith((" ", "+")) and not line.startswith("+++"))
        self.assertRegex(after, r"mutex_lock\(&mhi_cntrl->pm_mutex\);\s+"
                         r"mhi_deinit_dev_ctxt\(mhi_cntrl\);\s+if \(IS_ENABLED\(CONFIG_MHI_BUS_DEBUG\)\)"
                         r"\s+mutex_unlock\(&mhi_cntrl->pm_mutex\);")
        self.assertIn("mhi_debugfs_ctrl_head(m, mhi_event, er_ctxt);", after)
        body = after.split("static void mhi_debugfs_ctrl_head(", 1)[1].split("static int mhi_debugfs_events_show", 1)[0]
        tokens = ("MHI_ER_CTRL", "event->cl_manage", "event->offload_ev", "event->hw_ring",
                  "read_lock_irqsave(", "MHI_PM_POR", "MHI_STATE_READY", "event->irq >= cntrl->nr_irqs",
                  "cntrl->irq[event->irq]", "spin_trylock(", "tasklet_trylock(", "TASKLET_STATE_SCHED",
                  "head = ring->rp", "ring->el_size != sizeof(tre)", "ring->len % sizeof(tre)",
                  "mhi_debugfs_device_rp(ctxt)", "host >= ring->len", "host % sizeof(tre)",
                  "rp < ring->iommu_base", "rp - ring->iommu_base >= ring->len",
                  "(rp - ring->iommu_base) % sizeof(tre)", "if (host != device)", "dma_rmb();",
                  "READ_ONCE(head->dword[1])", "MHI_PKT_TYPE_STATE_CHANGE_EVENT",
                  "READ_ONCE(head->dword[0])", "dma_rmb();", "rp == mhi_debugfs_device_rp(ctxt)",
                  "TASKLET_STATE_SCHED", "tasklet_unlock(", "spin_unlock(", "read_unlock_irqrestore(",
                  "if (reason)", "sample=ready", "if (host == device)", "MHI_TRE_GET_EV_TYPE(&tre)",
                  "if (type == MHI_PKT_TYPE_STATE_CHANGE_EVENT)", "MHI_TRE_GET_EV_STATE(&tre)")
        pos = 0
        for token in tokens:
            pos = body.index(token, pos) + len(token)
        self.assertEqual(after.count("READ_ONCE(words["), 2)
        self.assertNotIn("READ_ONCE(ctxt->rp)", after)
        self.assertNotRegex(body, r"(?:ring|ctxt)->(?:wp|rp)\s*=(?!=)|head->ptr|mhi_to_virtual|"
                            r"mhi_(?:read_reg|write_reg|set_mhi_state|ring_er_db|recycle|process)|"
                            r"(?:enable|disable)_irq|tasklet_(?:schedule|disable)|wake_get|WRITE_ONCE")

    def test_assembly_stays_offline_and_does_not_build_the_kernel(self):
        for name in ("assemble_mainline", "build_mainline_rootfs", "build_mainline_initramfs", "pack_mainline_boot"):
            script = (ROOT / f"tools/{name}.sh").read_text()
            self.assertNotRegex(script, r"(?m)^[^#\n]*\b(?:fastboot|adb|modules_install)\b")
        rootfs = (ROOT / "tools/build_mainline_rootfs.sh").read_text()
        self.assertIn('cross_cc="${CROSS_COMPILE:-aarch64-linux-gnu-}gcc"', rootfs)
        self.assertIn("rdp-compat-shim.c", rootfs)
        for name in ("build_mainline_initramfs", "pack_mainline_boot"):
            self.assertNotIn("CROSS_COMPILE", (ROOT / f"tools/{name}.sh").read_text())


class MakeInvocation(unittest.TestCase):
    """Dry-run the public entry points to pin their argument plumbing."""

    def dry_run(self, target, **variables):
        env = dict(os.environ)
        # Recursive make would try to build the kernel; keep the dry run offline.
        env.pop("MAKEFLAGS", None)
        command = ["make", "-n", target, "MAKE=:"]
        command += [f"{name}={value}" for name, value in variables.items()]
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                                check=False, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_desktop_defaults_to_kde(self):
        self.assertIn('DESKTOP="kde" bash tools/assemble_mainline.sh',
                      self.dry_run("assemble", BUNDLE="/tmp/bundle", ASSEMBLY_OUTPUT="/tmp/out"))

    def test_psyche_desktop_alias_is_honoured(self):
        self.assertIn('DESKTOP="xfce" bash tools/assemble_mainline.sh',
                      self.dry_run("assemble", PSYCHE_DESKTOP="xfce",
                                   BUNDLE="/tmp/bundle", ASSEMBLY_OUTPUT="/tmp/out"))
        self.assertIn('DESKTOP="gnome" bash tools/assemble_mainline.sh',
                      self.dry_run("assemble", DESKTOP="gnome", PSYCHE_DESKTOP="xfce",
                                   BUNDLE="/tmp/bundle", ASSEMBLY_OUTPUT="/tmp/out"))

    def test_relative_build_paths_are_anchored_to_the_checkout(self):
        output = self.dry_run("kernel-bundle", MAKE=":", KBUILD_OUT="rel/kbuild", BUNDLE="rel/bundle")
        self.assertIn(f'O="{ROOT}/rel/kbuild"', output)
        self.assertIn(f'INSTALL_MOD_PATH="{ROOT}/rel/bundle/modules"', output)

    def test_release_verify_only_passes_a_bundle_when_one_is_named(self):
        self.assertIn('release_manifest.py verify "/tmp/manifest.json"',
                      self.dry_run("release-verify", MANIFEST="/tmp/manifest.json", BUNDLE=""))
        self.assertNotIn("--bundle", self.dry_run("release-verify", MANIFEST="/tmp/manifest.json", BUNDLE=""))
        self.assertIn('release_manifest.py verify "/tmp/manifest.json" --bundle "/tmp/bundle"',
                      self.dry_run("release-verify", MANIFEST="/tmp/manifest.json", BUNDLE="/tmp/bundle"))


class BundleManifest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "modules").mkdir()
        for name in TOP:
            (self.root / name).write_text(name)
        self.manifest = self.root / "SHA256SUMS"
        self.manifest.write_text("".join(f"{file_digest(self.root / name)}  ./{name}\n" for name in sorted(TOP)))

    def test_manifest_accepts_exact_bundle(self):
        self.assertEqual(verify_manifest(self.root), file_digest(self.manifest))

    def test_manifest_rejects_new_or_modified_file(self):
        image = self.root / "Image"
        image.write_text("different")
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            verify_manifest(self.root)
        image.write_text("Image")
        (self.root / "modules/unlisted").write_text("extra")
        with self.assertRaisesRegex(ValueError, "file list"):
            verify_manifest(self.root)

    def test_manifest_rejects_symlinks(self):
        (self.root / "modules/unlisted").symlink_to(self.root / "Image")
        with self.assertRaisesRegex(ValueError, "Unexpected bundle entry"):
            verify_manifest(self.root)



class RootfsPackagingShell(unittest.TestCase):
    """The packaging heredoc runs under `set -u` in an otherwise empty shell."""

    SHELL_BUILTINS = {
        "BASH", "BASH_SOURCE", "BASH_VERSION", "EUID", "HOME", "HOSTNAME", "IFS",
        "LINENO", "OLDPWD", "PATH", "PPID", "PWD", "RANDOM", "REPLY", "SECONDS", "UID",
    }

    def packaging_heredoc(self):
        script = (ROOT / "tools/build_mainline_rootfs.sh").read_text().splitlines()
        start = next(i for i, line in enumerate(script)
                     if line.strip().startswith("bash -euo pipefail <<'"))
        end = next(i for i in range(start + 1, len(script)) if script[i].strip() == "EOF")
        passed = set()
        for line in script[:start]:
            match = re.match(r'\s*([A-Z][A-Z0-9_]*)="\$', line)
            if match:
                passed.add(match.group(1))
        return script[start + 1:end], passed

    @staticmethod
    def _strip_comments(line):
        return line.split("#", 1)[0]

    def references(self, body):
        """Collect shell names a heredoc body expands, skipping literal heredocs."""
        names = set()
        literal = None
        for line in body:
            if literal is not None:
                if line.strip() == literal:
                    literal = None
                continue
            opener = re.search(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1", line)
            if opener and "<<<" not in line:
                literal = opener.group(2)
                line = line[:opener.start()]
            names.update(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)",
                                    self._strip_comments(line)))
        return names

    def definitions(self, body):
        names = set()
        for line in body:
            text = self._strip_comments(line)
            names.update(re.findall(r"(?:^|[\s;(])(?:local\s+|export\s+|readonly\s+)?"
                                    r"([A-Za-z_][A-Za-z0-9_]*)=", text))
            names.update(re.findall(r"\bfor\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\b", text))
            reader = re.search(r"\bread\s+(?:-\w+\s+)*(.+)$", text)
            if reader:
                names.update(word for word in reader.group(1).split()
                             if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", word))
        return names

    def test_packaging_heredoc_only_expands_names_it_is_given(self):
        body, passed = self.packaging_heredoc()
        expanded = self.references(body)
        self.assertIn("ROOTFS", expanded)
        unknown = expanded - passed - self.definitions(body) - self.SHELL_BUILTINS
        self.assertEqual(sorted(unknown), [])

    def test_packaging_heredoc_derives_overlay_paths_from_the_checkout(self):
        body, _ = self.packaging_heredoc()
        text = "\n".join(body)
        self.assertIn('overlays="$ROOT_DIR/nura_pmaports/rootfs"', text)
        self.assertNotIn("$root/", text)


if __name__ == "__main__":
    unittest.main()
