#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
import importlib.util,tempfile,unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('psyche_modem',ROOT/'nura_pmaports/rootfs/modem/usr/local/lib/psyche-modem/psyche_modem.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def lookup(node):
    return 'Service Version Instance Node Port\n'+'\n'.join(f'{s} 1 0 {node} {s+50}' for s in [1,3,11,5,16])

class ModemChecks(unittest.TestCase):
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
    def fixture(self,state='MISSION MODE',service_node=17):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);root=Path(tmp.name)
        endpoint=root/'sys/devices/platform/soc/pcie@1c10000/pci0002:00/0002:01:00.0'
        ctl=endpoint/'mhi1';ctl.mkdir(parents=True)
        bus=root/'sys/bus/mhi/devices';bus.mkdir(parents=True);(bus/'mhi1').symlink_to(ctl)
        pci=root/'sys/bus/pci/devices';pci.mkdir(parents=True);(pci/m.PCI_ADDRESS).symlink_to(endpoint)
        (endpoint/'vendor').write_text('0x17cb\n');(endpoint/'device').write_text('0x0306\n')
        ipcr=ctl/'mhi1_IPCR';ipcr.mkdir();(bus/'mhi1_IPCR').symlink_to(ipcr)
        drv=root/'sys/bus/mhi/drivers/qcom_mhi_qrtr';drv.mkdir(parents=True);(ipcr/'driver').symlink_to(drv)
        debug=root/'sys/kernel/debug/mhi/mhi1';debug.mkdir(parents=True)
        (debug/'states').write_text(f'PM state: M0 Device: Active MHI state: M0 EE: {state} wake: false\n')
        (debug/'channels').write_text('IPCR(20) state: 0x2\nIPCR(21) state: 0x2\n')
        (root/'fixtures').mkdir();(root/'fixtures/qrtr-lookup.txt').write_text(lookup(service_node))
        return root
    def test_full_fixture(self):
        r=m.live_report(self.fixture());self.assertTrue(r['ready_for_management'],r);self.assertEqual(r['modem_node'],17)
    def test_sbl_rejected_despite_services(self):
        self.assertFalse(m.live_report(self.fixture('SECONDARY BOOTLOADER'))['ready_for_management'])
    def test_wlan_firmware_rejected_despite_services(self):
        self.assertFalse(m.live_report(self.fixture('WLAN FIRMWARE'))['ready_for_management'])
    def test_wifi_mhi_does_not_count(self):
        root=self.fixture();(root/'sys/bus/mhi/devices/mhi1').unlink()
        self.assertFalse(m.live_report(root)['ready_for_management'])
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
        root=self.fixture()
        (root/f'sys/bus/pci/devices/{m.PCI_ADDRESS}/device').write_text('0x0304\n')
        (root/'sys/kernel/debug/mhi/mhi1/regdump').write_text('BHI_STATUS: 0xc0000000\n')
        report=m.live_report(root,boot_diagnostics=True)
        self.assertFalse(report['pci_id_matches'])
        self.assertIsNone(report['bhi_status_code'])
if __name__=='__main__':unittest.main()
