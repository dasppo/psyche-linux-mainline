# SPDX-License-Identifier: GPL-3.0-only
import copy
import importlib.util
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


TOOL = Path(__file__).resolve().parents[1] / "tools/usb_ethernet_host.py"
spec = importlib.util.spec_from_file_location("usb_ethernet_host_test", TOOL)
HOST = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = HOST
spec.loader.exec_module(HOST)


def selector(**changes):
    values = dict(vendor="1234", product="abcd", interface="1-2.3:1.0",
                  driver="cdc_ether", address="192.0.2.2/24")
    values.update(changes)
    return HOST.Selector(**values)


def event(**changes):
    value = dict(action="add", subsystem="net", name="enxnew",
                 parents=[dict(subsystem="usb", kernel="1-2.3:1.0", driver="cdc_ether",
                               attrs={}),
                          dict(subsystem="usb", kernel="1-2.3", driver="usb",
                               attrs={"idVendor": "1234", "idProduct": "abcd"})])
    value.update(changes)
    return value


def evaluate_rules(rules, device):
    """Small semantic fixture: every parent condition must match ONE ancestor.

    The real udev parser is exercised separately. This fixture models the
    parent-match and delayed RUN semantics without querying host devices.
    """
    lines = [line for line in rules.splitlines() if line and not line.startswith("#")]
    token = re.compile(r'([A-Z]+)(?:\{([^}]+)\})?(==|!=|:=|\+=|=)"([^"]*)"')
    parsed = []
    for line in lines:
        pieces = line.split(", ")
        matches = [token.fullmatch(piece) for piece in pieces]
        if not all(matches):
            raise AssertionError(f"unsupported rule in semantic fixture: {line}")
        parsed.append([match.groups() for match in matches])
    labels = {parts[0][3]: index for index, parts in enumerate(parsed)
              if len(parts) == 1 and parts[0][0] == "LABEL"}
    environment = {}
    locked = set()
    commands = []
    index = 0
    while index < len(parsed):
        parts = parsed[index]
        index += 1
        parents = []
        matched = True
        for key, attribute, operation, expected in parts:
            if operation not in ("==", "!="):
                continue
            if key in ("SUBSYSTEMS", "KERNELS", "DRIVERS", "ATTRS"):
                parents.append((key, attribute, expected))
                continue
            if key == "ENV":
                actual = environment.get(attribute, "")
            else:
                actual = device[{"ACTION": "action", "SUBSYSTEM": "subsystem"}[key]]
            matched &= (actual == expected) if operation == "==" else (actual != expected)
        if parents:
            def matches_parent(parent):
                for key, attribute, expected in parents:
                    actual = (parent["attrs"].get(attribute, "") if key == "ATTRS" else
                              parent[{"SUBSYSTEMS": "subsystem", "KERNELS": "kernel",
                                      "DRIVERS": "driver"}[key]])
                    if actual != expected:
                        return False
                return True
            matched &= any(matches_parent(parent) for parent in device["parents"])
        if not matched:
            continue
        for key, attribute, operation, value in parts:
            if operation in ("==", "!="):
                continue
            if key == "GOTO":
                index = labels[value]
            elif key == "ENV":
                if attribute not in locked:
                    environment[attribute] = value
                    if operation == ":=":
                        locked.add(attribute)
            elif key == "RUN":
                commands.append(value)
    return environment, [command.replace("$name", device["name"]) for command in commands]


class UsbEthernetHostTests(unittest.TestCase):
    def setUp(self):
        self.rules = HOST.generate_rules([selector()], "/usr/sbin/ip")

    def test_matches_device_and_interface_on_separate_usb_ancestors(self):
        environment, commands = evaluate_rules(self.rules, event())
        self.assertEqual(environment.get("NM_UNMANAGED"), "1")
        self.assertEqual(commands, ["/usr/sbin/ip link set dev enxnew up",
                                    "/usr/sbin/ip -4 address replace 192.0.2.2/24 dev enxnew"])
        self.assertEqual(environment.get(HOST.MARKER), "")

    def test_semantic_fixture_rejects_combined_parent_matches(self):
        invalid = ('SUBSYSTEM=="net", ATTRS{idVendor}=="1234", '
                   'KERNELS=="1-2.3:1.0", DRIVERS=="cdc_ether", RUN+="unexpected"')
        self.assertEqual(evaluate_rules(invalid, event())[1], [])

    def test_every_identity_field_is_required(self):
        for field in ("vendor", "product", "port", "interface", "driver"):
            with self.subTest(field=field):
                device = event()
                if field in ("vendor", "product"):
                    key = "idVendor" if field == "vendor" else "idProduct"
                    device["parents"][1]["attrs"][key] = "ffff"
                elif field == "port":
                    device["parents"][1]["kernel"] = "1-2.4"
                else:
                    key = "kernel" if field == "interface" else "driver"
                    device["parents"][0][key] = "1-2.3:1.1" if key == "kernel" else "rndis_host"
                environment, commands = evaluate_rules(self.rules, device)
                self.assertNotIn("NM_UNMANAGED", environment)
                self.assertEqual(commands, [])

    def test_non_add_and_non_network_events_do_nothing(self):
        for device in (event(action="remove"), event(action="change"),
                       event(action="move"), event(subsystem="block")):
            with self.subTest(device=device):
                self.assertEqual(evaluate_rules(self.rules, device), ({}, []))

    def test_name_is_resolved_for_each_final_interface_name(self):
        for name in ("enp0s1u2", "eth9"):
            with self.subTest(name=name):
                commands = evaluate_rules(self.rules, event(name=name))[1]
                self.assertEqual(commands[0], f"/usr/sbin/ip link set dev {name} up")
                self.assertEqual(commands[1],
                                 f"/usr/sbin/ip -4 address replace 192.0.2.2/24 dev {name}")

    def test_later_unmatched_selectors_preserve_networkmanager_property(self):
        rules = HOST.generate_rules([selector(), selector(vendor="4321")], "/sbin/ip")
        self.assertEqual(evaluate_rules(rules, event())[0]["NM_UNMANAGED"], "1")

    def test_two_gadget_personalities_receive_their_own_addresses(self):
        second = selector(vendor="4321", product="dcba", interface="1-2.3:2.0",
                          driver="rndis_host", address="198.51.100.2/24")
        rules = HOST.generate_rules([selector(), second], "/sbin/ip")
        device = event(name="usb0")
        device["parents"][0].update(kernel="1-2.3:2.0", driver="rndis_host")
        device["parents"][1]["attrs"] = {"idVendor": "4321", "idProduct": "dcba"}
        self.assertEqual(evaluate_rules(rules, device)[1],
                         ["/sbin/ip link set dev usb0 up",
                          "/sbin/ip -4 address replace 198.51.100.2/24 dev usb0"])
        # The marker from a successful device match must not reach the next selector.
        mismatch = copy.deepcopy(device)
        mismatch["parents"][1]["attrs"] = {"idVendor": "1234", "idProduct": "abcd"}
        self.assertEqual(evaluate_rules(rules, mismatch)[1], [])

    def test_rejects_missing_and_duplicate_selectors(self):
        for selectors in ([], [selector(), selector(address="192.0.2.3/24")]):
            with self.subTest(selectors=selectors), self.assertRaises(ValueError):
                HOST.generate_rules(selectors, "/sbin/ip")

    def test_rejects_nonliteral_identity_inputs(self):
        invalid = {"vendor": ["123", "12345", "12*4", '1234"'],
                   "product": ["abcd\n", "../x", "?bcd"],
                   "interface": ["1-2.3", "1-2.*:1.0", "1-2.3:1.*", "1-2.3:0.0",
                                 "1-2.3:1.0\n", '1-2.3:1.0", RUN+="bad'],
                   "driver": ["*", "cdc_ether|rndis_host", "cdc_ether\n", "$name"]}
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    selector(**{field: value})

    def test_rejects_invalid_and_nonhost_addresses(self):
        for address in ("192.0.2.2", "192.0.2.0/24", "192.0.2.255/24", "0.0.0.0/24",
                        "127.0.0.2/8", "224.0.0.1/24", "255.255.255.255/32",
                        "192.0.2.2/33", "::1/64",
                        "192.0.2.2/24\nRUN=bad", '192.0.2.2/24"'):
            with self.subTest(address=address), self.assertRaises(ValueError):
                selector(address=address)
        self.assertEqual(selector(address="192.0.2.0/31").address, "192.0.2.0/31")
        self.assertEqual(selector(address="192.0.2.2/32").address, "192.0.2.2/32")

    def test_validates_literal_absolute_ip_command(self):
        for command in ("ip", "/usr/bin/not-ip", "/tmp/../sbin/ip", "/usr//sbin/ip",
                        "/tmp/./ip", "/tmp/with space/ip", "/tmp/$name/ip", "/tmp/%k/ip",
                        "/tmp/$(id)/ip", "/usr/sbin/ip\n"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                HOST.generate_rules([selector()], command)
        self.assertEqual(selector(vendor="ABCD").vendor, "abcd")

    def test_cli_generates_only_stdout_without_running_or_installing(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, TOOL, "--ip-command", "/nonexistent/ip", "--device",
                 "1234", "abcd", "1-2.3:1.0", "cdc_ether", "192.0.2.2/24"],
                cwd=directory, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertIn('/nonexistent/ip link set dev $name up', result.stdout)
            self.assertEqual(list(Path(directory).iterdir()), [])
        result = subprocess.run([sys.executable, TOOL, "--ip-command", "/sbin/ip", "--device",
                                 "1234", "abcd", "*", "cdc_ether", "192.0.2.2/24"],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")

    def test_generated_rules_pass_the_real_udev_parser_when_available(self):
        udevadm = shutil.which("udevadm")
        if not udevadm:
            self.skipTest("udevadm is unavailable")
        help_text = subprocess.run([udevadm, "--help"], text=True, capture_output=True,
                                   check=True).stdout
        if "verify" not in help_text:
            self.skipTest("udevadm verify is unavailable")
        with tempfile.TemporaryDirectory() as directory:
            rules = Path(directory) / "99-usb-ethernet-host.rules"
            rules.write_text(self.rules, encoding="ascii")
            result = subprocess.run([udevadm, "verify", str(rules)], text=True,
                                    capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
