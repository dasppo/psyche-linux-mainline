# SPDX-License-Identifier: GPL-3.0-only
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import assert_safety_guard
from check_kernel_config import settings


CONTAINERS = ROOT / "nura_pmaports/rootfs/containers"
SHARED = ROOT / "shared/rootfs"
BUILD = ROOT / "tools/build_mainline_rootfs.sh"
AUDIT = ROOT / "tools/audit_mainline_rootfs.py"
FRAGMENT = ROOT / "kernel/configs/psyche.fragment"

# A container engine cannot start without these, so they are both in the
# fragment and in the guard that fails a build which drops them.
ESSENTIAL = (
    "CONFIG_NAMESPACES",
    "CONFIG_NET_NS",
    "CONFIG_PID_NS",
    "CONFIG_IPC_NS",
    "CONFIG_UTS_NS",
    "CONFIG_USER_NS",
    "CONFIG_CGROUPS",
    "CONFIG_MEMCG",
    "CONFIG_CGROUP_PIDS",
    "CONFIG_CPUSETS",
    "CONFIG_BLK_CGROUP",
    "CONFIG_OVERLAY_FS",
    "CONFIG_SECCOMP_FILTER",
    "CONFIG_KEYS",
    "CONFIG_VETH",
    "CONFIG_BRIDGE",
    "CONFIG_NF_TABLES",
    "CONFIG_NF_NAT",
    "CONFIG_NETFILTER_XTABLES_LEGACY",
    "CONFIG_IP_NF_IPTABLES_LEGACY",
    "CONFIG_IP_NF_TARGET_MASQUERADE",
)


class KernelSupport(unittest.TestCase):
    def test_fragment_enables_every_essential_setting(self):
        fragment = settings(FRAGMENT)
        for symbol in ESSENTIAL:
            with self.subTest(symbol=symbol):
                self.assertEqual(fragment.get(symbol), "y")

    def test_guard_requires_the_settings_a_container_engine_needs(self):
        required = set(assert_safety_guard.REQUIRED_CONFIGS)
        for symbol in ("CONFIG_NAMESPACES=y", "CONFIG_NET_NS=y", "CONFIG_PID_NS=y",
                       "CONFIG_USER_NS=y", "CONFIG_CGROUPS=y", "CONFIG_MEMCG=y",
                       "CONFIG_CGROUP_PIDS=y", "CONFIG_OVERLAY_FS=y", "CONFIG_VETH=y",
                       "CONFIG_BRIDGE=y", "CONFIG_NF_TABLES=y",
                       "CONFIG_NETFILTER_XTABLES_LEGACY=y",
                       "CONFIG_IP_NF_IPTABLES_LEGACY=y", "CONFIG_SECCOMP_FILTER=y",
                       "CONFIG_KEYS=y"):
            with self.subTest(setting=symbol):
                self.assertIn(symbol, required)

    def test_every_required_setting_is_in_the_fragment(self):
        # The guard reads the fragment, and the build compares the fragment with
        # the resolved .config; a required setting missing from the fragment
        # would fail every build instead of protecting one.
        fragment = settings(FRAGMENT)
        for setting in assert_safety_guard.REQUIRED_CONFIGS:
            symbol, _, value = setting.partition("=")
            with self.subTest(setting=setting):
                self.assertEqual(fragment.get(symbol), value)

    def test_fragment_keeps_container_support_built_in(self):
        # =m would put the prerequisites behind module loading, which is the
        # service that needs them.
        fragment = settings(FRAGMENT)
        modules = [symbol for symbol in ESSENTIAL if fragment.get(symbol) == "m"]
        self.assertEqual(modules, [])


class DaemonConfiguration(unittest.TestCase):
    def test_daemon_configuration_is_valid_json_with_the_expected_choices(self):
        document = json.loads((SHARED / "etc/docker/daemon.json").read_text())
        self.assertEqual(document["data-root"], "/var/lib/docker")
        self.assertEqual(document["storage-driver"], "overlay2")
        # The cgroup driver must stay auto-detected: pinning it would break
        # every distribution whose init system differs from this one's.
        self.assertNotIn("exec-opts", document)
        self.assertTrue(document["iptables"])
        self.assertTrue(document["ip-forward"])
        # The kernel fragment does not enable IPv6 netfilter, so asking for it
        # would only produce daemon warnings on every start.
        self.assertFalse(document["ip6tables"])
        self.assertTrue(document["live-restore"])
        self.assertEqual(document["log-driver"], "local")
        self.assertEqual(document["log-opts"], {"max-size": "10m", "max-file": "3"})

    def test_openrc_options_stay_shell_assignments(self):
        text = (CONTAINERS / "etc/conf.d/docker").read_text()
        assignments = [line for line in text.splitlines()
                       if line and not line.lstrip().startswith("#")]
        self.assertEqual(assignments, ['docker_opts="--log-level=warn"'])

    def test_the_daemon_configuration_is_shared_by_every_init_system(self):
        self.assertTrue((SHARED / "etc/docker/daemon.json").is_file())
        self.assertFalse((CONTAINERS / "etc/docker/daemon.json").exists())
        audit = AUDIT.read_text()
        self.assertIn('ROOT / "shared/rootfs/etc/docker/daemon.json"', audit)
        self.assertIn('b"cgroupdriver" not in daemon', audit)

    def test_overlay_files_do_not_reference_a_host_path(self):
        # Split so the literal host prefix itself is not in the published tree.
        host_home = "/" + "home/"
        for path in list(CONTAINERS.rglob("*")) + [SHARED / "etc/docker/daemon.json"]:
            if path.is_file():
                text = path.read_text()
                with self.subTest(file=path.name):
                    self.assertNotIn(str(ROOT), text)
                    self.assertNotIn(host_home, text)


class PrerequisiteCheck(unittest.TestCase):
    SCRIPT = CONTAINERS / "usr/local/sbin/psyche-containers-check"

    def stage(self, *, namespaces=True, controllers=True, overlayfs=True, seccomp=True):
        """Build a fake /proc and /sys tree for the checker's --root mode."""
        import tempfile
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        if namespaces:
            for namespace in ("ipc", "net", "pid", "user", "uts", "mnt"):
                path = root / f"proc/self/ns/{namespace}"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("")
        (root / "proc").mkdir(parents=True, exist_ok=True)
        filesystems = "nodev\tsysfs\nnodev\tproc\n"
        if overlayfs:
            filesystems += "nodev\toverlay\n"
        (root / "proc/filesystems").write_text(filesystems)
        seccomp_dir = root / "proc/sys/kernel/seccomp"
        if seccomp:
            seccomp_dir.mkdir(parents=True, exist_ok=True)
            (seccomp_dir / "actions_avail").write_text(
                "kill_process kill_thread trap errno user_notif trace log allow\n")
        if controllers:
            for controller in ("cgroup.controllers", "memory", "pids", "cpuset"):
                path = root / f"sys/fs/cgroup/{controller}"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("")
        return root

    def run_check(self, root):
        return subprocess.run(["sh", str(self.SCRIPT), "--root", str(root)],
                              capture_output=True, text=True)

    def test_a_complete_kernel_reports_ready(self):
        result = self.run_check(self.stage())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("container support: ready", result.stdout)
        self.assertNotIn("FAIL:", result.stdout)

    def test_each_missing_prerequisite_is_named(self):
        cases = {
            "namespace": dict(namespaces=False),
            "cgroup": dict(controllers=False),
            "overlayfs": dict(overlayfs=False),
            "seccomp": dict(seccomp=False),
        }
        for label, options in cases.items():
            with self.subTest(missing=label):
                result = self.run_check(self.stage(**options))
                self.assertEqual(result.returncode, 1)
                self.assertIn("container support: incomplete", result.stdout)
                self.assertIn("FAIL:", result.stdout)

    def test_missing_overlayfs_explains_the_storage_driver(self):
        result = self.run_check(self.stage(overlayfs=False))
        self.assertIn("overlay2 storage driver cannot start", result.stdout)

    def test_seccomp_without_filter_mode_is_reported(self):
        root = self.stage()
        (root / "proc/sys/kernel/seccomp/actions_avail").write_text(
            "kill_process kill_thread\n")
        result = self.run_check(root)
        self.assertEqual(result.returncode, 1)
        self.assertIn("seccomp filter mode is unavailable", result.stdout)

    def test_unknown_argument_is_rejected(self):
        result = subprocess.run(["sh", str(self.SCRIPT), "--nonsense"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr)

    def test_scripts_are_valid_posix_shell(self):
        for relative in ("usr/local/sbin/psyche-containers-check",
                         "etc/local.d/containers.start"):
            with self.subTest(script=relative):
                result = subprocess.run(["sh", "-n", str(CONTAINERS / relative)],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_checker_reports_every_prerequisite_the_fragment_enables(self):
        text = (CONTAINERS / "usr/local/sbin/psyche-containers-check").read_text()
        for marker in ("ipc", "net", "pid", "user", "uts", "mnt",
                       "cgroup.controllers", "memory", "pids", "cpuset",
                       "overlay", "seccomp"):
            with self.subTest(marker=marker):
                self.assertIn(marker, text)
        self.assertIn('exit "$failed"', text)

    def test_checker_reports_the_cgroup_driver_the_init_system_selects(self):
        root = self.stage()
        (root / "proc/1").mkdir(parents=True, exist_ok=True)
        (root / "proc/1/comm").write_text("systemd\n")
        result = self.run_check(root)
        self.assertIn("cgroup driver: systemd", result.stdout)
        (root / "proc/1/comm").write_text("init\n")
        result = self.run_check(root)
        self.assertIn("cgroup driver: cgroupfs", result.stdout)
        self.assertEqual(result.returncode, 0)

    def test_boot_entry_point_runs_the_checker(self):
        text = (CONTAINERS / "etc/local.d/containers.start").read_text()
        self.assertIn("exec /usr/local/sbin/psyche-containers-check", text)


class BuildGate(unittest.TestCase):
    def setUp(self):
        self.build = BUILD.read_text()
        self.audit = AUDIT.read_text()

    def test_gate_defaults_to_off(self):
        self.assertIn("containers=${PSYCHE_CONTAINERS:-0}", self.build)

    def test_gate_rejects_anything_but_zero_or_one(self):
        self.assertIn("PSYCHE_CONTAINERS must be 0 or 1", self.build)
        self.assertIn("PSYCHE_CONTAINERS must be 0 or 1", self.audit)

    def test_gate_is_passed_into_the_packaging_heredoc(self):
        self.assertIn('CONTAINERS="$containers"', self.build)
        self.assertIn('if [[ $CONTAINERS == 1 ]]; then', self.build)

    def test_overlay_is_installed_only_under_the_gate(self):
        install_block = self.build.split("if [[ $CONTAINERS == 1 ]]; then", 1)[1]
        self.assertIn('"$shared/etc/docker/daemon.json"', install_block)
        for rel in ("etc/conf.d/docker",
                    "usr/local/sbin/psyche-containers-check",
                    "etc/local.d/containers.start"):
            with self.subTest(file=rel):
                self.assertIn(f"containers/{rel}", install_block)

    def test_enabling_the_engine_without_the_package_fails_the_build(self):
        self.assertIn('if [[ -e "$ROOTFS/etc/init.d/docker" ]]', self.build)
        self.assertIn("PSYCHE_CONTAINERS=1 but the docker service is not installed", self.build)

    def test_audit_rejects_a_daemon_configuration_without_the_gate(self):
        self.assertIn('read("stat", "/etc/docker/daemon.json", allow_missing=True) is None',
                      self.audit)
        self.assertIn("Docker configuration is present without PSYCHE_CONTAINERS=1",
                      self.audit)

    def test_audit_checks_the_data_root_and_service_registration(self):
        self.assertIn('read("stat", "/var/lib/docker")', self.audit)
        self.assertIn('"docker" in names("/etc/runlevels/default")', self.audit)
        self.assertIn("Docker data root is not root-owned mode 0710", self.audit)

    def test_cached_package_list_is_pinned_and_parseable(self):
        lines = [line for line in (CONTAINERS / "cached-packages.txt").read_text().splitlines()
                 if line and not line.startswith("#")]
        self.assertEqual(len(lines), len(set(lines)))
        names = []
        for line in lines:
            with self.subTest(package=line):
                match = re.fullmatch(r"([a-z0-9][a-z0-9+_.-]*)-[0-9][^/]*\.apk", line)
                self.assertIsNotNone(match, line)
                self.assertEqual(line, line.split("/")[-1])
                names.append(match.group(1))
        for expected in ("docker", "docker-engine", "docker-cli", "docker-cli-buildx",
                         "docker-cli-compose", "docker-openrc",
                         "containerd", "runc", "tini-static", "iptables"):
            with self.subTest(package=expected):
                self.assertIn(expected, names)

    def test_builder_reads_the_container_cache_only_under_the_gate(self):
        self.assertIn('cached_lists=("$overlays/modem/cached-packages.txt")', self.build)
        self.assertIn('cached_lists+=("$overlays/containers/cached-packages.txt")', self.build)

    def test_builder_installs_the_engine_packages(self):
        for package in ("docker", "docker-engine", "docker-cli", "docker-cli-buildx",
                        "docker-cli-compose", "docker-openrc",
                        "containerd", "runc", "tini-static", "iptables"):
            with self.subTest(package=package):
                self.assertIn(package, self.build.split("apk_args+=(docker", 1)[1].split(")", 1)[0])

    def test_missing_cached_packages_are_reported_together(self):
        # One file per failed run would turn topping up the cache into a
        # guessing game, so the builder has to collect the whole gap first.
        self.assertIn("missing_cached=()", self.build)
        self.assertIn("missing_cached+=(", self.build)
        self.assertIn('printf \'[FAIL] %d cached package(s) missing from %s:', self.build)
        self.assertNotIn('printf \'[FAIL] Missing cached package:', self.build)

    def test_audit_requires_the_container_packages_to_be_installed(self):
        self.assertIn('cached_lists.append("nura_pmaports/rootfs/containers/cached-packages.txt")',
                      self.audit)
        self.assertIn('require(cached_packages <= packages', self.audit)

    def test_data_root_is_created_root_owned(self):
        self.assertIn('install -d -m 0710 -o 0 -g 0 "$ROOTFS/var/lib/docker"', self.build)


if __name__ == "__main__":
    unittest.main()
