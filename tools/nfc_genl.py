#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""List NFC controllers or enable a caller-selected controller using Netlink."""
import argparse
import errno
import json
import math
import os
import socket
import struct
import sys
import time


NETLINK_GENERIC = 16
GENL_ID_CTRL = 16
CTRL_CMD_NEWFAMILY = 1
CTRL_CMD_GETFAMILY = 3
CTRL_ATTR_FAMILY_ID = 1
CTRL_ATTR_FAMILY_NAME = 2
NFC_CMD_GET_DEVICE = 1
NFC_CMD_DEV_UP = 2
NFC_ATTR_DEVICE_INDEX = 1
NFC_ATTR_DEVICE_NAME = 2
NFC_ATTR_PROTOCOLS = 3
NFC_ATTR_DEVICE_POWERED = 12

NLM_F_REQUEST = 0x01
NLM_F_MULTI = 0x02
NLM_F_ACK = 0x04
NLM_F_DUMP_INTR = 0x10
NLM_F_DUMP = 0x300
NLMSG_NOOP = 1
NLMSG_ERROR = 2
NLMSG_DONE = 3
NLMSG_OVERRUN = 4
NL_HEADER = struct.Struct("=IHHII")
GENL_HEADER = struct.Struct("=BBH")
ATTR_HEADER = struct.Struct("=HH")


def attribute(kind, value):
    length = ATTR_HEADER.size + len(value)
    return ATTR_HEADER.pack(length, kind) + value + bytes(-length % 4)


def unpack_records(data, header):
    """Decode complete length-prefixed records with four-byte alignment."""
    records = []
    offset = 0
    while offset < len(data):
        if len(data) - offset < header.size:
            raise ValueError("Truncated Netlink record header")
        length, *fields = header.unpack_from(data, offset)
        end = offset + length
        if length < header.size or end > len(data):
            raise ValueError("Invalid Netlink record length")
        records.append((fields, data[offset + header.size:end]))
        offset = (end + 3) & ~3
        if offset > len(data) and end != len(data):
            raise ValueError("Truncated Netlink record padding")
    return records


def attributes(payload, command):
    if len(payload) < GENL_HEADER.size:
        raise ValueError("Truncated Generic Netlink header")
    if GENL_HEADER.unpack_from(payload)[0] != command:
        raise ValueError("Unexpected Generic Netlink reply command")
    result = {}
    for (kind,), value in unpack_records(payload[GENL_HEADER.size:], ATTR_HEADER):
        if kind in result:
            raise ValueError(f"Duplicate Netlink attribute {kind}")
        result[kind] = value
    return result


def scalar(values, kind, format_string):
    try:
        return struct.unpack(format_string, values[kind])[0]
    except (KeyError, struct.error):
        raise ValueError(f"Missing or invalid Netlink attribute {kind}") from None


def device(payload):
    values = attributes(payload, NFC_CMD_GET_DEVICE)
    name = values.get(NFC_ATTR_DEVICE_NAME, b"")
    if not name.endswith(b"\0") or b"\0" in name[:-1]:
        raise ValueError("Missing or invalid NFC device name")
    powered = scalar(values, NFC_ATTR_DEVICE_POWERED, "=B")
    if powered not in (0, 1):
        raise ValueError("Invalid NFC powered state")
    return {
        "index": scalar(values, NFC_ATTR_DEVICE_INDEX, "=I"),
        "name": name[:-1].decode("utf-8"),
        "protocols": scalar(values, NFC_ATTR_PROTOCOLS, "=I"),
        "powered": bool(powered),
    }


class NfcClient:
    def __init__(self, sock, timeout):
        self.sock = sock
        self.timeout = timeout
        self.sequence = 0
        self.port_id = sock.getsockname()[0]

    def request(self, family, command, values=b"", *, dump=False, ack_only=False):
        self.sequence = self.sequence % 0xffffffff + 1
        flags = NLM_F_REQUEST | NLM_F_ACK
        if dump:
            flags |= NLM_F_DUMP
        version = 2 if family == GENL_ID_CTRL else 1
        payload = GENL_HEADER.pack(command, version, 0) + values
        request = NL_HEADER.pack(NL_HEADER.size + len(payload), family, flags,
                                 self.sequence, self.port_id) + payload
        deadline = time.monotonic() + self.timeout
        self.sock.settimeout(self.timeout)
        if self.sock.send(request) != len(request):
            raise OSError(errno.EIO, "Incomplete Netlink request")

        replies = []
        acknowledged = False
        finished = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for Netlink completion")
            self.sock.settimeout(remaining)
            try:
                data, _ancillary, recv_flags, sender = self.sock.recvmsg(65536)
            except socket.timeout as exc:
                raise TimeoutError("Timed out waiting for Netlink completion") from exc
            if sender[0] != 0:
                continue
            if recv_flags & socket.MSG_TRUNC or not data:
                raise ValueError("Incomplete Netlink datagram")
            # Decode the whole datagram before accepting any completion message.
            messages = unpack_records(data, NL_HEADER)
            for (kind, flags, sequence, _port_id), payload in messages:
                if sequence != self.sequence:
                    continue
                if flags & NLM_F_DUMP_INTR:
                    raise OSError(errno.EINTR, "Netlink dump was interrupted")
                if kind == NLMSG_NOOP:
                    continue
                if kind == NLMSG_ERROR:
                    if len(payload) < 4 + NL_HEADER.size:
                        raise ValueError("Truncated Netlink acknowledgement")
                    original = payload[4:4 + NL_HEADER.size]
                    if original != request[:NL_HEADER.size]:
                        raise ValueError("Netlink acknowledgement request mismatch")
                    error = struct.unpack_from("=i", payload)[0]
                    if error > 0:
                        raise ValueError("Invalid Netlink error code")
                    if error:
                        raise OSError(-error, os.strerror(-error))
                    acknowledged = True
                elif kind == NLMSG_DONE:
                    if not dump or len(payload) < 4:
                        raise ValueError("Invalid Netlink dump completion")
                    error = struct.unpack_from("=i", payload)[0]
                    if error > 0:
                        raise ValueError("Invalid Netlink dump error code")
                    if error:
                        raise OSError(-error, os.strerror(-error))
                    finished = True
                elif kind == NLMSG_OVERRUN:
                    raise OSError(errno.ENOBUFS, "Netlink messages were lost")
                elif kind == family and not ack_only:
                    if bool(flags & NLM_F_MULTI) != dump:
                        raise ValueError("Unexpected Netlink multipart reply")
                    replies.append(payload)
                else:
                    raise ValueError("Unexpected Netlink reply type")
            if dump and finished:
                return replies
            if not dump and acknowledged and (ack_only or replies):
                return replies

    def family_id(self):
        replies = self.request(GENL_ID_CTRL, CTRL_CMD_GETFAMILY,
                               attribute(CTRL_ATTR_FAMILY_NAME, b"nfc\0"))
        if len(replies) != 1:
            raise ValueError("Expected one NFC family reply")
        values = attributes(replies[0], CTRL_CMD_NEWFAMILY)
        if values.get(CTRL_ATTR_FAMILY_NAME) != b"nfc\0":
            raise ValueError("NFC family name mismatch")
        family = scalar(values, CTRL_ATTR_FAMILY_ID, "=H")
        if family <= GENL_ID_CTRL:
            raise ValueError("Invalid NFC family ID")
        return family

    def list_devices(self, family):
        replies = self.request(family, NFC_CMD_GET_DEVICE, dump=True)
        devices = [device(payload) for payload in replies]
        if len({item["index"] for item in devices}) != len(devices):
            raise ValueError("Duplicate NFC device index in dump")
        return devices

    def power_up(self, family, index):
        values = attribute(NFC_ATTR_DEVICE_INDEX, struct.pack("=I", index))
        self.request(family, NFC_CMD_DEV_UP, values, ack_only=True)
        replies = self.request(family, NFC_CMD_GET_DEVICE, values)
        if len(replies) != 1:
            raise ValueError("Expected one NFC device reply")
        result = device(replies[0])
        if result["index"] != index:
            raise ValueError("NFC device index mismatch")
        if not result["powered"]:
            raise OSError(errno.EIO, "NFC controller is not powered after DEV_UP")
        return result


def timeout_value(value):
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be finite and positive")
    return timeout


def device_index(value):
    index = int(value)
    if not 0 <= index <= 0xffffffff:
        raise argparse.ArgumentTypeError("device index must fit an unsigned 32-bit integer")
    return index


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=timeout_value, default=3.0,
                        help="seconds allowed for each request (default: 3)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="list registered NFC controllers")
    up = commands.add_parser("up", help="enable the specified NFC controller")
    up.add_argument("index", type=device_index)
    args = parser.parse_args(argv)
    try:
        with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_GENERIC) as sock:
            sock.bind((0, 0))
            sock.connect((0, 0))
            client = NfcClient(sock, args.timeout)
            family = client.family_id()
            if args.command == "list":
                result = {"devices": client.list_devices(family)}
            else:
                result = client.power_up(family, args.index)
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
