#!/usr/bin/env python3
"""Read-only modem state report."""
import argparse,json,re,subprocess
from pathlib import Path

REQUIRED_SERVICES={1:'WDS',3:'NAS',11:'UIM'}
OPTIONAL_SERVICES={5:'WMS',16:'LOC',9:'VOICE',33:'IMSS',36:'IMSA'}
_LIVE_ROOT = Path('/')
_PCI_ADDRESS = r'[0-9a-fA-F]{4,8}:[0-9a-fA-F]{2}:[01][0-9a-fA-F]\.[0-7]'
SDX55M_PCI_ID={'vendor':'0x17cb','device':'0x0306',
               'subsystem_vendor':'0x17cb','subsystem_device':'0x010c'}

def parse_lookup(text):
    rows=set()
    for line in text.splitlines():
        fields=line.split()
        if len(fields)<5:continue
        try:
            values=tuple(int(v,16) if v.lower().startswith('0x') else int(v,10) for v in fields[:5])
        except ValueError:continue
        if all(v>=0 for v in values):rows.add(values)
    return [{'service':s,'version':v,'instance':i,'node':n,'port':p} for s,v,i,n,p in sorted(rows)]

def choose_node(rows,requested=None):
    services={}
    for row in rows:services.setdefault(row['node'],set()).add(row['service'])
    matches=[n for n,s in services.items() if set(REQUIRED_SERVICES)<=s]
    if requested is not None:
        if requested not in matches:raise ValueError('Requested node does not advertise WDS/NAS/UIM')
        return requested
    if len(matches)!=1:raise ValueError(f'Expected one modem node, found {len(matches)}; explicit selection required')
    return matches[0]

def parse_state(text):
    # The host reports state and EE together, followed by a separate counters line.
    lines = [line for line in text.splitlines() if 'MHI state:' in line]
    if len(lines) != 1 or lines[0].count('MHI state:') != 1 or lines[0].count('EE:') > 1:
        return {'ee': None, 'mhi_state': None}
    host = lines[0].split('MHI state:', 1)[1]
    state, _, ee = host.partition('EE:')
    return {'ee': ee.partition('wake:')[0].strip() or None, 'mhi_state': state.strip() or None}

def parse_boot_registers(text):
    device=re.search(r'(?m)^Device EE: (.+?) state: (\S[^\r\n]*)$',text)
    registers={name:int(value,16) for name,value in re.findall(
        r'(?m)^(BHI_STATUS|BHI_ERRCODE): 0x([0-9a-fA-F]{1,8})$',text)}
    status=registers.get('BHI_STATUS')
    ee,state=device.groups() if device else (None,None)
    return {'device_ee':None if ee=='INVALID_EE' else ee,
            'device_mhi_state':None if state=='Unknown state' else state,
            'bhi_status_code':status>>30 if status is not None else None,
            'bhi_error_code':registers.get('BHI_ERRCODE')}

def channel_health(text):
    enabled = {}
    for match in re.finditer(r'(?m)^(\w+)\(([0-9]{1,5})\) state:[ \t]*(0x[0-9a-fA-F]+)(?=[ \t]|$)', text):
        key = match[1], int(match[2])
        enabled[key] = enabled.get(key, True) and int(match[3], 16) == 2
    return {'ipcr_enabled': all(enabled.get(('IPCR', n)) for n in (20, 21)),
            'hw_data_enabled': all(enabled.get(('IP_HW0', n)) for n in (100, 101))}


def _resolve(path):
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def _read(path):
    # Attribute and debug files must belong to the selected device, not aliases.
    if _resolve(path) != path:
        return ''
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return ''


def _bus_devices(root, bus, pattern):
    directory = root / 'sys/bus' / bus / 'devices'
    if _resolve(directory) != directory:
        return []
    devices = []
    try:
        for link in directory.iterdir():
            if not re.fullmatch(pattern, link.name):
                continue
            target = _resolve(link)
            if (target is not None and target.name == link.name
                    and root / 'sys/devices' in target.parents and target.is_dir()):
                devices.append(target)
    except OSError:
        return []
    return devices


def _topology(root):
    if root is None:
        return 0, None, None
    endpoints = [d for d in _bus_devices(root, 'pci', _PCI_ADDRESS)
                 if all(_read(d / key) == value for key, value in SDX55M_PCI_ID.items())]
    if len(endpoints) != 1:
        return len(endpoints), None, None
    endpoint = endpoints[0]
    controllers = []
    for device in _bus_devices(root, 'mhi', r'mhi[0-9]+'):
        pci_parent = next((p for p in device.parents if re.fullmatch(_PCI_ADDRESS, p.name)), None)
        if pci_parent == endpoint:
            controllers.append(device)
    return 1, endpoint, controllers[0] if len(controllers) == 1 else None


def _ipcr_bound(root, controller):
    # MHI clients are direct children of their controller. Check both bus links.
    bus = root / 'sys/bus/mhi'
    client = controller / f'{controller.name}_IPCR'
    if _resolve(bus / 'devices' / client.name) != client:
        return False
    expected = bus / 'drivers/qcom_mhi_qrtr'
    try:
        return _resolve(client / 'driver') == expected and expected.is_dir()
    except OSError:
        return False


def _snapshot(root, topology, boot_diagnostics=False):
    count, endpoint, controller = topology
    name = controller.name if controller else None
    identity = {'pci_address': endpoint.name if endpoint else None,
                'pci_id_matches': endpoint is not None, 'mhi_controller': name}
    debug = root / 'sys/kernel/debug/mhi' / name if name else None
    state = parse_state(_read(debug / 'states') if debug else '')
    if boot_diagnostics:
        return {**identity, 'driver_ee': state['ee'], 'driver_mhi_state': state['mhi_state'],
                **parse_boot_registers(_read(debug / 'regdump') if debug else ''),
                'scope': 'Read-only MHI boot snapshot; not a readiness test.'}

    health = channel_health(_read(debug / 'channels') if debug else '')
    bound = controller is not None and _ipcr_bound(root, controller)
    reasons = []
    if endpoint is None:
        reasons.append(f'Expected one SDX55M PCI endpoint, found {count}')
    elif controller is None:
        reasons.append('No unique MHI controller mapped to the matching modem endpoint')
    if state['ee'] != 'MISSION MODE':
        reasons.append('AMSS execution environment not positively observed')
    if state['mhi_state'] not in ('M0', 'M2'):
        reasons.append('MHI is not in an active/idle mission state')
    if not health['ipcr_enabled'] or not bound:
        reasons.append('IPCR channels/QRTR driver are not healthy')
    return {**identity, **state, **health, 'ipcr_bound': bound, 'reasons': reasons}


def _lookup(root):
    if root != _LIVE_ROOT:
        return parse_lookup(_read(root / 'fixtures/qrtr-lookup.txt'))
    result = subprocess.run(['qrtr-lookup'], capture_output=True, text=True, timeout=8, check=True)
    return parse_lookup(result.stdout)


def live_report(sysroot=Path('/'), requested=None, *, boot_diagnostics=False):
    root = _resolve(sysroot)
    if root == _LIVE_ROOT and sysroot != _LIVE_ROOT:
        root = None  # A fixture path resolving to the host root cannot enable discovery.
    topology = _topology(root)
    report = _snapshot(root, topology, boot_diagnostics)
    if boot_diagnostics:
        return report

    # Device links may disappear while reading debugfs or waiting for QRTR.
    rows = []
    node = None
    if not report['reasons']:
        current = _topology(root)
        if current != topology:
            report = _snapshot(root, current)
            report['reasons'].append('Modem topology changed before discovery')
    if not report['reasons']:
        try:
            rows = _lookup(root)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            report['reasons'].append('qrtr-lookup unavailable or failed')
        else:
            current = _topology(root)
            report = _snapshot(root, current)
            if current != topology:
                report['reasons'].append('Modem topology changed during discovery')
    if not report['reasons']:
        try:
            node = choose_node(rows, requested)
        except ValueError as error:
            report['reasons'].append(str(error))
    services = sorted({r['service'] for r in rows if r['node'] == node}) if node is not None else []
    return {**report, 'modem_node': node, 'services': services,
            'transport': f'qrtr://{node}' if node is not None else None,
            'ready_for_management': not report['reasons'],
            'scope': 'Discovery only; does not prove SIM, data, SMS, GNSS, IMS or suspend/wake.'}

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--node',type=int)
    mode=ap.add_mutually_exclusive_group()
    mode.add_argument('--require-ready',action='store_true')
    mode.add_argument('--boot-diagnostics',action='store_true',help='Read driver and hardware MHI states without QRTR discovery')
    ap.add_argument('--sysroot',type=Path,default=Path('/'),help='Read fixture files without host commands')
    args=ap.parse_args()
    if args.boot_diagnostics and args.node is not None:
        ap.error('--node is only for QRTR discovery')
    report=live_report(args.sysroot,args.node,boot_diagnostics=args.boot_diagnostics)
    print(json.dumps(report,indent=2))
    return 2 if args.require_ready and not report['ready_for_management'] else 0
if __name__=='__main__':raise SystemExit(main())
