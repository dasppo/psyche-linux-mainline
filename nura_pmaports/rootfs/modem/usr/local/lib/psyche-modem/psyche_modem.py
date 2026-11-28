#!/usr/bin/env python3
"""Read-only modem state report."""
import argparse,json,re,subprocess
from pathlib import Path

REQUIRED_SERVICES={1:'WDS',3:'NAS',11:'UIM'}
OPTIONAL_SERVICES={5:'WMS',16:'LOC',9:'VOICE',33:'IMSS',36:'IMSA'}
PCI_ADDRESS='0002:01:00.0'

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
    ee=re.search(r'(?m)\bEE:[ \t]*(\S[^\r\n]*?)(?:[ \t]+wake:|$)',text)
    mhi=re.search(r'(?m)\bMHI state:[ \t]*(\S[^\r\n]*?)(?:[ \t]+EE:|$)',text)
    return {'ee':ee.group(1) if ee else None,'mhi_state':mhi.group(1) if mhi else None}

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
    rows={}
    for m in re.finditer(r'(?m)^([\w]+)\((\d+)\) state:\s*(0x[0-9a-fA-F]+)',text):
        rows[(m[1],int(m[2]))]=int(m[3],16)
    return {'ipcr_enabled':all(rows.get(('IPCR',n))==2 for n in (20,21)),
            'hw_data_enabled':all(rows.get(('IP_HW0',n))==2 for n in (100,101))}

def live_report(sysroot=Path('/'),requested=None,*,boot_diagnostics=False):
    reasons=[]
    def read(p):
        try:return (sysroot/p.lstrip('/')).read_text().strip()
        except (OSError,UnicodeError):return ''
    pci_ok=read(f'/sys/bus/pci/devices/{PCI_ADDRESS}/vendor')=='0x17cb' and read(f'/sys/bus/pci/devices/{PCI_ADDRESS}/device')=='0x0306'
    if not pci_ok:reasons.append('PCIe2 17cb:0306 not observed')
    controllers=[]
    devices=sysroot/'sys/bus/mhi/devices'
    for d in sorted(devices.glob('mhi*')):
        if re.fullmatch(r'mhi\d+',d.name) and PCI_ADDRESS in d.resolve().parts:controllers.append(d)
    name=controllers[0].name if len(controllers)==1 else None
    if boot_diagnostics and not pci_ok:
        name=None
    debug=f'/sys/kernel/debug/mhi/{name}' if name is not None else None
    state=parse_state(read(f'{debug}/states') if debug else '')
    if boot_diagnostics:
        return {'pci_address':PCI_ADDRESS,'pci_id_matches':pci_ok,'mhi_controller':name,
                'driver_ee':state['ee'],'driver_mhi_state':state['mhi_state'],
                **parse_boot_registers(read(f'{debug}/regdump') if debug else ''),
                'scope':'Read-only MHI boot snapshot; not a readiness test.'}
    health={'ipcr_enabled':False,'hw_data_enabled':False};ipcr_bound=False
    if debug:
        health=channel_health(read(f'{debug}/channels'))
        ipcr=devices/f'{name}_IPCR/driver'
        ipcr_bound=ipcr.is_symlink() and ipcr.resolve().name=='qcom_mhi_qrtr'
    else:reasons.append('No unique MHI controller mapped to the PCIe2 endpoint')
    if state['ee']!='MISSION MODE':reasons.append('AMSS execution environment not positively observed')
    if state['mhi_state'] not in ('M0','M2'):reasons.append('MHI is not in an active/idle mission state')
    if not health['ipcr_enabled'] or not ipcr_bound:reasons.append('IPCR channels/QRTR driver are not healthy')
    rows=[];node=None
    # A fixture sysroot never runs commands on the host.
    if sysroot==Path('/'):
        try:
            result=subprocess.run(['qrtr-lookup'],capture_output=True,text=True,timeout=8,check=True)
            rows=parse_lookup(result.stdout)
        except (OSError,subprocess.SubprocessError):reasons.append('qrtr-lookup unavailable or failed')
    else:rows=parse_lookup(read('/fixtures/qrtr-lookup.txt'))
    try:node=choose_node(rows,requested)
    except ValueError as e:reasons.append(str(e))
    services=sorted({r['service'] for r in rows if r['node']==node}) if node is not None else []
    return {'pci_address':PCI_ADDRESS,'pci_id_matches':pci_ok,'mhi_controller':name,**state,**health,'ipcr_bound':ipcr_bound,'modem_node':node,'services':services,'transport':f'qrtr://{node}' if node is not None else None,'ready_for_management':not reasons,'reasons':reasons,'scope':'Discovery only; does not prove SIM, data, SMS, GNSS, IMS or suspend/wake.'}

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
