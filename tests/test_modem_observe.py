#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
import importlib.util,io,json,sys,tempfile,unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('psyche_modem',ROOT/'nura_pmaports/rootfs/modem/usr/local/lib/psyche-modem/psyche_modem.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def lookup(node):
    return 'Service Version Instance Node Port\n'+'\n'.join(f'{s} 1 0 {node} {s+50}' for s in [1,3,11,5,16])

class ModemChecks(unittest.TestCase):
    def setUp(self):
        runner = mock.patch.object(m.subprocess, 'run', side_effect=AssertionError('unexpected command'))
        self.run_command = runner.start()
        self.addCleanup(runner.stop)

    def assert_no_transport(self, report):
        self.assertFalse(report['ready_for_management'], report)
        self.assertTrue(report['reasons'])
        self.assertIsNone(report['modem_node'])
        self.assertIsNone(report['transport'])
        self.assertEqual(report['services'], [])

    def assert_discovery_skipped(self, root):
        with mock.patch.object(m, '_lookup', wraps=m._lookup) as discover:
            report = m.live_report(root, requested=17)
        discover.assert_not_called()
        self.run_command.assert_not_called()
        self.assert_no_transport(report)
        return report

    def test_nonzero_node(self):self.assertEqual(m.choose_node(m.parse_lookup(lookup(9))),9)
    def test_ambiguous_nodes(self):
        rows=m.parse_lookup(lookup(4)+'\n'+lookup(9))
        with self.assertRaises(ValueError):m.choose_node(rows)
        self.assertEqual(m.choose_node(rows,9),9)
    def test_missing_service(self):
        rows=[r for r in m.parse_lookup(lookup(8)) if r['service']!=11]
        with self.assertRaises(ValueError):m.choose_node(rows)
    def test_malformed(self):self.assertEqual(m.parse_lookup('imei='+'3'*15+'\n-1 0 0 0 0\nnot a table'),[])
    def test_dedup(self):self.assertEqual(len(m.parse_lookup(lookup(7)+'\n'+lookup(7))),5)
    def test_amss_positive(self):
        state=m.parse_state('PM state: M0 Device: Active MHI state: M0 EE: MISSION MODE wake: false')
        self.assertEqual(state['ee'],'MISSION MODE')
    def test_sbl_not_mission(self):
        self.assertEqual(m.parse_state('MHI state: READY EE: SECONDARY BOOTLOADER')['ee'],'SECONDARY BOOTLOADER')
    def test_enabled_channels(self):self.assertTrue(m.channel_health('IPCR(20) state: 0x2\nIPCR(21) state: 0x2')['ipcr_enabled'])
    def test_incomplete_channels(self):self.assertFalse(m.channel_health('IPCR(20) state: 0x2')['ipcr_enabled'])
    def add_endpoint(self,root,address):
        domain=address.split(':',1)[0]
        endpoint=root/f'sys/devices/platform/soc/pcie@1c10000/pci{domain}:00/{address}'
        endpoint.mkdir(parents=True)
        pci=root/'sys/bus/pci/devices';pci.mkdir(parents=True,exist_ok=True)
        (pci/address).symlink_to(endpoint)
        (endpoint/'vendor').write_text('0x17cb\n');(endpoint/'device').write_text('0x0306\n')
        (endpoint/'subsystem_vendor').write_text('0x17cb\n')
        (endpoint/'subsystem_device').write_text('0x010c\n')
        return endpoint
    def fixture(self, state='MISSION MODE', service_node=17, *, address='0002:01:00.0', name='mhi1'):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        ctl = self.add_endpoint(root, address)/name
        ctl.mkdir()
        bus = root/'sys/bus/mhi/devices'
        bus.mkdir(parents=True)
        (bus/name).symlink_to(ctl)
        ipcr = ctl/f'{name}_IPCR'
        ipcr.mkdir()
        (bus/ipcr.name).symlink_to(ipcr)
        drv = root/'sys/bus/mhi/drivers/qcom_mhi_qrtr'
        drv.mkdir(parents=True)
        (ipcr/'driver').symlink_to(drv)
        debug = root/'sys/kernel/debug/mhi'/name
        debug.mkdir(parents=True)
        (debug/'states').write_text(f'PM state: M0 Device: Active MHI state: M0 EE: {state} wake: false\n')
        (debug/'channels').write_text('IPCR(20) state: 0x2\nIPCR(21) state: 0x2\n')
        (root/'fixtures').mkdir();(root/'fixtures/qrtr-lookup.txt').write_text(lookup(service_node))
        return root
    def test_full_fixture(self):
        report = m.live_report(self.fixture())
        self.assertTrue(report['ready_for_management'], report)
        self.assertEqual(report['modem_node'], 17)
        self.assertEqual(report['services'], [1, 3, 5, 11, 16])
        self.assertEqual(report['transport'], 'qrtr://17')
        self.assertTrue(report['ipcr_bound'])
        self.assertFalse(report['hw_data_enabled'])
        self.run_command.assert_not_called()

    def test_idle_controller_runs_one_mock_lookup(self):
        root = self.fixture()
        (root/'sys/kernel/debug/mhi/mhi1/states').write_text(
            'PM state: M2 Device: Active MHI state: M2 EE: MISSION MODE wake: false\n')
        self.run_command.side_effect = None
        self.run_command.return_value.stdout = lookup(23)
        with mock.patch.object(m, '_LIVE_ROOT', root):
            report = m.live_report(root)
        self.assertTrue(report['ready_for_management'], report)
        self.assertEqual(report['transport'], 'qrtr://23')
        self.run_command.assert_called_once_with(
            ['qrtr-lookup'], capture_output=True, text=True, timeout=8, check=True)

    def test_lookup_errors_leave_no_transport(self):
        root = self.fixture()
        with mock.patch.object(m, '_LIVE_ROOT', root):
            for error in (FileNotFoundError(), m.subprocess.TimeoutExpired('qrtr-lookup', 8),
                          m.subprocess.CalledProcessError(1, 'qrtr-lookup'), UnicodeError()):
                with self.subTest(error=error):
                    self.run_command.side_effect = error
                    self.assert_no_transport(m.live_report(root))

    def test_no_transport_without_valid_node_selection(self):
        root = self.fixture()
        rows = root/'fixtures/qrtr-lookup.txt'
        rows.write_text(lookup(4) + '\n' + lookup(9))
        self.assert_no_transport(m.live_report(root))
        self.assert_no_transport(m.live_report(root, requested=17))
        self.assertEqual(m.live_report(root, requested=4)['transport'], 'qrtr://4')
        rows.write_text('1 1 0 4 50\n3 1 0 4 51\n11 1 0 9 52\n')
        self.assert_no_transport(m.live_report(root))

    def test_renumbered_endpoint_ignores_other_sdx55_variant(self):
        root = self.fixture(address='0005:02:00.0', name='mhi12')
        other = self.add_endpoint(root, '0002:01:00.0')
        (other/'subsystem_device').write_text('0x0200\n')
        wifi = self.add_endpoint(root, '0000:01:00.0')
        (wifi/'device').write_text('0x1101\n')
        for endpoint, name in ((other, 'mhi1'), (wifi, 'mhi0')):
            (endpoint/name).mkdir()
            (root/'sys/bus/mhi/devices'/name).symlink_to(endpoint/name)
        report = m.live_report(root, boot_diagnostics=True)
        self.assertTrue(report['pci_id_matches'])
        self.assertEqual(report['pci_address'], '0005:02:00.0')
        self.assertEqual(report['mhi_controller'], 'mhi12')
        self.assertTrue(m.live_report(root)['ready_for_management'])
    def test_duplicate_matching_endpoints_are_ambiguous(self):
        root=self.fixture()
        self.add_endpoint(root,'0005:02:00.0')
        report=m.live_report(root,boot_diagnostics=True)
        self.assertFalse(report['pci_id_matches'])
        self.assertIsNone(report['pci_address'])
        self.assertIsNone(report['mhi_controller'])
        self.assert_discovery_skipped(root)

    def test_duplicate_controllers_and_removed_endpoint(self):
        root = self.fixture()
        bus = root/'sys/bus/mhi/devices'
        endpoint = root/'sys/bus/pci/devices/0002:01:00.0'
        (endpoint/'mhi7').mkdir()
        (bus/'mhi7').symlink_to(endpoint.resolve()/'mhi7')
        self.assertIsNone(self.assert_discovery_skipped(root)['mhi_controller'])
        (bus/'mhi7').unlink()
        endpoint.unlink()
        self.assertFalse(self.assert_discovery_skipped(root)['pci_id_matches'])

    def test_endpoint_disappears_before_lookup(self):
        root = self.fixture()
        parse = m.channel_health
        def remove_endpoint(text):
            (root/'sys/bus/pci/devices/0002:01:00.0').unlink(missing_ok=True)
            return parse(text)
        with mock.patch.object(m, 'channel_health', side_effect=remove_endpoint):
            report = self.assert_discovery_skipped(root)
        self.assertFalse(report['pci_id_matches'])
        self.assertIsNone(report['mhi_controller'])

    def test_changes_during_lookup_discard_results(self):
        for target in ('sys/bus/pci/devices/0002:01:00.0', 'sys/bus/mhi/devices/mhi1',
                       'sys/bus/mhi/devices/mhi1_IPCR/driver',
                       'sys/kernel/debug/mhi/mhi1/states', 'sys/kernel/debug/mhi/mhi1/channels'):
            with self.subTest(target=target):
                root = self.fixture()
                def remove_during_lookup(*args, **kwargs):
                    (root/target).unlink()
                    return mock.Mock(stdout=lookup(17))
                self.run_command.side_effect = remove_during_lookup
                self.run_command.reset_mock()
                with mock.patch.object(m, '_LIVE_ROOT', root):
                    self.assert_no_transport(m.live_report(root))
                self.run_command.assert_called_once()

    def test_broken_or_cyclic_links(self):
        for target in ('sys/bus/pci/devices/0002:01:00.0', 'sys/bus/mhi/devices/mhi1',
                       'sys/bus/mhi/devices/mhi1_IPCR', 'sys/bus/mhi/devices/mhi1_IPCR/driver'):
            for cycle in (False, True):
                with self.subTest(target=target, cycle=cycle):
                    root = self.fixture()
                    link = root/target
                    link.unlink()
                    link.symlink_to(link if cycle else root/'missing/qcom_mhi_qrtr')
                    self.assertFalse(self.assert_discovery_skipped(root)['ipcr_bound'])

    def test_ipcr_must_belong_to_selected_controller(self):
        for target in ('mhi0/mhi1_IPCR', 'mhi1/mhi1_DUN', 'mhi1/mhi0/mhi1_IPCR'):
            with self.subTest(target=target):
                root = self.fixture()
                bus = root/'sys/bus/mhi/devices'
                foreign = (bus/'mhi1').resolve().parent/target
                foreign.mkdir(parents=True)
                (foreign/'driver').symlink_to(root/'sys/bus/mhi/drivers/qcom_mhi_qrtr')
                (bus/'mhi1_IPCR').unlink()
                (bus/'mhi1_IPCR').symlink_to(foreign)
                self.assertFalse(self.assert_discovery_skipped(root)['ipcr_bound'])

    def test_driver_must_be_the_mhi_bus_driver(self):
        for target in ('sys/bus/pci/drivers/qcom_mhi_qrtr', 'sys/bus/mhi/drivers/other'):
            with self.subTest(target=target):
                root = self.fixture()
                (root/target).mkdir(parents=True)
                driver = root/'sys/bus/mhi/devices/mhi1_IPCR/driver'
                driver.unlink()
                driver.symlink_to(root/target)
                self.assertFalse(self.assert_discovery_skipped(root)['ipcr_bound'])

    def test_missing_and_disabled_channels(self):
        for state in ('', 'IPCR(20) state: 0x2', 'IPCR(20) state: 0x2\nIPCR(21) state: 0x0',
                      'IPCR(20) state: 0x2\nIPCR(21) state: 0x2invalid'):
            with self.subTest(channels=state):
                root = self.fixture()
                (root/'sys/kernel/debug/mhi/mhi1/channels').write_text(state)
                self.assertFalse(self.assert_discovery_skipped(root)['ipcr_enabled'])

    def test_host_state_cannot_be_assembled_from_unrelated_rows(self):
        for state in ('Device EE: MISSION MODE wake: false\nMHI state: M0 EE: WLAN FIRMWARE',
                      'MHI state: M0 EE: MISSION MODE\nMHI state: READY EE: PRIMARY BOOTLOADER',
                      'MHI state: M0\nEE: MISSION MODE'):
            with self.subTest(state=state):
                root = self.fixture()
                (root/'sys/kernel/debug/mhi/mhi1/states').write_text(state)
                with mock.patch.object(m, '_LIVE_ROOT', root):
                    self.assert_discovery_skipped(root)

    def test_aliased_debugfs_and_pci_attributes_are_not_evidence(self):
        for target in ('sys/kernel/debug/mhi/mhi1/states', 'sys/kernel/debug/mhi/mhi1/channels',
                       'sys/bus/pci/devices/0002:01:00.0/subsystem_device'):
            with self.subTest(target=target):
                root = self.fixture()
                attribute = root/target
                foreign = root/'foreign'
                foreign.write_text(attribute.read_text())
                attribute.unlink()
                attribute.symlink_to(foreign)
                self.assert_discovery_skipped(root)

    def test_wrong_controller_name_and_nested_pci_parent(self):
        for target in ('mhi9', '0002:02:00.0/mhi1'):
            with self.subTest(target=target):
                root = self.fixture()
                link = root/'sys/bus/mhi/devices/mhi1'
                other = link.resolve().parent/target
                other.mkdir(parents=True)
                link.unlink()
                link.symlink_to(other)
                self.assertIsNone(self.assert_discovery_skipped(root)['mhi_controller'])

    def test_missing_or_inactive_host_state(self):
        for state in ('', 'EE: MISSION MODE', 'MHI state: M0', 'MHI state: M3 EE: MISSION MODE',
                      'MHI state: READY EE: MISSION MODE', 'MHI state: SYS ERROR EE: MISSION MODE'):
            with self.subTest(state=state):
                root = self.fixture()
                (root/'sys/kernel/debug/mhi/mhi1/states').write_text(state)
                self.assert_discovery_skipped(root)

    def test_sbl_rejected_despite_services(self):
        self.assert_discovery_skipped(self.fixture('SECONDARY BOOTLOADER'))
    def test_wlan_firmware_rejected_despite_services(self):
        self.assert_discovery_skipped(self.fixture('WLAN FIRMWARE'))
    def test_wifi_mhi_does_not_count(self):
        root=self.fixture()
        controller=root/'sys/bus/mhi/devices/mhi1'
        controller.unlink()
        wifi=root/'sys/devices/platform/soc/pcie@1c00000/pci0000:00/0000:01:00.0/mhi1'
        wifi.mkdir(parents=True)
        controller.symlink_to(wifi)
        report=self.assert_discovery_skipped(root)
        self.assertTrue(report['pci_id_matches'])
        self.assertIsNone(report['mhi_controller'])

    def test_boot_diagnostics_skips_discovery_even_when_healthy(self):
        root = self.fixture()
        with mock.patch.object(m, '_LIVE_ROOT', root), mock.patch.object(m, 'parse_lookup') as parse:
            report = m.live_report(root, boot_diagnostics=True)
        self.run_command.assert_not_called()
        parse.assert_not_called()
        self.assertEqual(report['driver_ee'], 'MISSION MODE')
        self.assertNotIn('services', report)
        self.assertNotIn('transport', report)

    def test_cli_require_ready_and_boot_diagnostics(self):
        root = self.fixture()
        for flags, status in ((['--require-ready', '--node', '17'], 0),
                              (['--require-ready', '--node', '4'], 2),
                              (['--boot-diagnostics'], 0)):
            with self.subTest(flags=flags), mock.patch.object(
                    sys, 'argv', ['observe', '--sysroot', str(root), *flags]), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(m.main(), status)
                report = json.loads(out.getvalue())
                if '--require-ready' in flags:
                    self.assertEqual(report['ready_for_management'], status == 0)
                else:
                    self.assertNotIn('ready_for_management', report)
        self.run_command.assert_not_called()

    def test_boot_diagnostics_distinguishes_host_and_device(self):
        root=self.fixture('PRIMARY BOOTLOADER')
        (root/'sys/kernel/debug/mhi/mhi1/regdump').write_text(
            'Device EE: SECONDARY BOOTLOADER state: READY\n'
            'BHI_STATUS: 0x80000007\nBHI_ERRCODE: 0x0\nBHI_ERRDBG1: 0x11\n')
        report=m.live_report(root,boot_diagnostics=True)
        self.assertEqual(report['driver_ee'],'PRIMARY BOOTLOADER')
        self.assertEqual(report['driver_mhi_state'],'M0')
        self.assertEqual(report['device_ee'],'SECONDARY BOOTLOADER')
        self.assertEqual(report['device_mhi_state'],'READY')
        self.assertEqual(report['bhi_status_code'],2)
        self.assertEqual(report['bhi_error_code'],0)
        self.assertNotIn('modem_node',report)
        self.assertNotIn('ready_for_management',report)
    def test_boot_diagnostics_sys_error(self):
        state=m.parse_state('MHI state: SYS ERROR EE: SECONDARY BOOTLOADER wake: false')
        self.assertEqual(state,{'mhi_state':'SYS ERROR','ee':'SECONDARY BOOTLOADER'})
        registers=m.parse_boot_registers('Device EE: PRIMARY BOOTLOADER state: SYS ERROR\n'
                                        'BHI_STATUS: 0xc0000000\nBHI_ERRCODE: 0x4')
        self.assertEqual(registers['device_mhi_state'],'SYS ERROR')
        self.assertEqual(registers['bhi_status_code'],3)
        self.assertEqual(registers['bhi_error_code'],4)
    def test_boot_diagnostics_missing_registers(self):
        report=m.live_report(self.fixture('PRIMARY BOOTLOADER'),boot_diagnostics=True)
        self.assertEqual(report['driver_ee'],'PRIMARY BOOTLOADER')
        for field in ('device_ee','device_mhi_state','bhi_status_code','bhi_error_code'):
            self.assertIsNone(report[field])
    def test_boot_diagnostics_invalid_hardware_read(self):
        result=m.parse_boot_registers('Device EE: INVALID_EE state: Unknown state\nBHI_STATUS: 0x0')
        self.assertIsNone(result['device_ee'])
        self.assertIsNone(result['device_mhi_state'])
        self.assertEqual(result['bhi_status_code'],0)
    def test_boot_diagnostics_skips_mismatched_endpoint(self):
        for attribute in ('device','subsystem_vendor','subsystem_device'):
            with self.subTest(attribute=attribute):
                root=self.fixture()
                (root/'sys/bus/pci/devices/0002:01:00.0'/attribute).write_text('0x0000\n')
                (root/'sys/kernel/debug/mhi/mhi1/regdump').write_text('BHI_STATUS: 0xc0000000\n')
                report=m.live_report(root,boot_diagnostics=True)
                self.assertFalse(report['pci_id_matches'])
                self.assertIsNone(report['mhi_controller'])
                self.assertIsNone(report['bhi_status_code'])
                report=m.live_report(root)
                self.assertFalse(report['ready_for_management'])
                self.assertIsNone(report['transport'])
if __name__=='__main__':unittest.main()
