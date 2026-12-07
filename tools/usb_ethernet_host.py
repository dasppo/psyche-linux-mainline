#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Generate host udev rules for explicitly selected USB Ethernet interfaces."""
import argparse
from dataclasses import dataclass
import ipaddress
from pathlib import PurePosixPath
import re


MARKER = ".USB_ETHERNET_HOST_MATCH"
END_LABEL = "usb_ethernet_host_end"


@dataclass(frozen=True)
class Selector:
    vendor: str
    product: str
    interface: str
    driver: str
    address: str

    def __post_init__(self):
        for field in ("vendor", "product"):
            value = getattr(self, field)
            if not re.fullmatch(r"[0-9a-fA-F]{4}", value):
                raise ValueError(f"{field} must contain exactly four hexadecimal digits")
            object.__setattr__(self, field, value.lower())
        # A USB device and its interface have different sysfs ancestors, for
        # example 1-2.3 and 1-2.3:1.0. Neither selector accepts wildcards.
        if not re.fullmatch(
                r"[1-9][0-9]*-[1-9][0-9]*(?:\.[1-9][0-9]*)*:[1-9][0-9]*\.(?:0|[1-9][0-9]*)",
                self.interface):
            raise ValueError("interface must be a complete USB interface name such as 1-2.3:1.0")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.driver):
            raise ValueError("driver must be a literal USB network driver name")
        try:
            address = ipaddress.IPv4Interface(self.address)
        except ipaddress.AddressValueError as error:
            raise ValueError("address must be an IPv4 interface with a prefix") from error
        if "/" not in self.address:
            raise ValueError("address must include an explicit IPv4 prefix")
        if (address.ip.is_unspecified or address.ip.is_multicast or address.ip.is_loopback
                or address.ip == ipaddress.IPv4Address("255.255.255.255")):
            raise ValueError("address must be a unicast host IPv4 address")
        if address.network.prefixlen < 31 and address.ip in (
                address.network.network_address, address.network.broadcast_address):
            raise ValueError("address must not be the subnet or broadcast address")
        object.__setattr__(self, "address", str(address))

    @property
    def port(self):
        return self.interface.partition(":")[0]


def validate_ip_command(command):
    path = PurePosixPath(command)
    if (not path.is_absolute() or path.name != "ip" or str(path) != command
            or any(part in (".", "..") for part in path.parts)
            or not re.fullmatch(r"/(?:[A-Za-z0-9_+.-]+/)*ip", command)):
        raise ValueError("ip-command must be a literal absolute path ending in /ip")
    return command


def generate_rules(selectors, ip_command):
    """Return rules only; never install them or execute network commands.

    udev requires all parent matches on one line to refer to the same
    ancestor. Match device VID/PID/port first, then its interface and driver.
    The dot-prefixed marker is event-local and cleared between selectors.
    """
    ip_command = validate_ip_command(ip_command)
    selectors = list(selectors)
    if not selectors:
        raise ValueError("at least one USB interface selector is required")
    seen = set()
    lines = [
        "# Generated USB Ethernet host rules.",
        "# Review before installation. Commands run only for matching net add events.",
        f'ACTION!="add", GOTO="{END_LABEL}"',
        f'SUBSYSTEM!="net", GOTO="{END_LABEL}"',
    ]
    for selector in selectors:
        identity = (selector.vendor, selector.product, selector.interface, selector.driver)
        if identity in seen:
            raise ValueError("duplicate USB interface selector")
        seen.add(identity)
        lines.extend([
            f'ENV{{{MARKER}}}=""',
            f'SUBSYSTEMS=="usb", KERNELS=="{selector.port}", '
            f'ATTRS{{idVendor}}=="{selector.vendor}", '
            f'ATTRS{{idProduct}}=="{selector.product}", ENV{{{MARKER}}}="1"',
            f'ENV{{{MARKER}}}=="1", SUBSYSTEMS=="usb", '
            f'KERNELS=="{selector.interface}", DRIVERS=="{selector.driver}", '
            'ENV{NM_UNMANAGED}="1", '
            f'RUN+="{ip_command} link set dev $name up", '
            f'RUN+="{ip_command} -4 address replace {selector.address} dev $name"',
        ])
    lines.extend([f'ENV{{{MARKER}}}=""', f'LABEL="{END_LABEL}"', ""])
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--device", action="append", nargs=5, required=True,
        metavar=("VID", "PID", "USB_INTERFACE", "DRIVER", "IPV4_CIDR"),
        help="exact USB identity and host address; repeat for each gadget personality")
    parser.add_argument("--ip-command", required=True, help="absolute host path to iproute2 ip")
    args = parser.parse_args(argv)
    try:
        rules = generate_rules((Selector(*values) for values in args.device), args.ip_command)
    except ValueError as error:
        parser.error(str(error))
    print(rules, end="")


if __name__ == "__main__":
    main()
