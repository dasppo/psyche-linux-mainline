# SPDX-License-Identifier: GPL-3.0-only
import contextlib
import errno
import io
import json
from pathlib import Path
import socket
import struct
import sys
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import nfc_genl


FAMILY = 77
PORT = 41


def packet(kind, sequence, payload=b"", flags=0):
    size = 16 + len(payload)
    return struct.pack("=IHHII", size, kind, flags, sequence, PORT) + payload + bytes(-size % 4)


def attr(kind, value):
    size = 4 + len(value)
    return struct.pack("=HH", size, kind) + value + bytes(-size % 4)


def reply(family, sequence, command, values, flags=0):
    return packet(family, sequence, struct.pack("=BBH", command, 1, 0) + values, flags)


def ack(sequence, error=0, family=FAMILY, original_sequence=None,
        request_size=28, request_flags=5):
    original = struct.pack("=IHHII", request_size, family, request_flags,
                           sequence if original_sequence is None else original_sequence, PORT)
    return packet(2, sequence, struct.pack("=i", error) + original, 0x100)


def family_reply():
    values = attr(1, struct.pack("=H", FAMILY)) + attr(2, b"nfc\0")
    return reply(16, 1, 1, values) + ack(1, family=16)


def device_values(index=7, powered=1):
    return (attr(1, struct.pack("=I", index)) + attr(2, b"nfc-test\0")
            + attr(3, struct.pack("=I", 0x20)) + attr(12, bytes([powered])))


def device_reply(sequence, index=7, powered=1, flags=0):
    return reply(FAMILY, sequence, 1, device_values(index, powered), flags)


def done(sequence=2, error=0, flags=2):
    return packet(3, sequence, struct.pack("=i", error), flags)


class FakeSocket:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []
        self.timeouts = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def bind(self, address):
        self.bound = address

    def connect(self, address):
        self.connected = address

    def getsockname(self):
        return (PORT, 0)

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def send(self, request):
        self.requests.append(request)
        return len(request)

    def recvmsg(self, size):
        try:
            response = next(self.responses)
        except StopIteration:
            raise socket.timeout() from None
        if isinstance(response, BaseException):
            raise response
        if isinstance(response, tuple):
            data, flags, address = response
            return data, [], flags, address
        return response, [], 0, (0, 0)


class NfcNetlinkTests(unittest.TestCase):
    def run_tool(self, arguments, responses, *, success=True):
        sock = FakeSocket(responses)
        output = io.StringIO()
        errors = io.StringIO()
        with patch.object(nfc_genl.socket, "socket", return_value=sock) as factory:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                result = nfc_genl.main(arguments)
        factory.assert_called_once_with(socket.AF_NETLINK, socket.SOCK_RAW, 16)
        self.assertEqual(result, 0 if success else 1, errors.getvalue())
        self.assertTrue(sock.closed)
        self.assertEqual(sock.connected, (0, 0))
        if success:
            self.assertEqual(errors.getvalue(), "")
            data = json.loads(output.getvalue())
        else:
            self.assertEqual(output.getvalue(), "")
            self.assertIn("[FAIL]", errors.getvalue())
            data = None
        return sock, data, errors.getvalue()

    def test_list_decodes_all_messages_and_aligned_attributes(self):
        first = reply(FAMILY, 2, 1, attr(99, b"x") + device_values(), 2)
        batch = first + device_reply(2, index=9, powered=0, flags=2) + done()
        sock, result, _ = self.run_tool(["list"], [family_reply(), batch])
        self.assertEqual([item["index"] for item in result["devices"]], [7, 9])
        self.assertEqual([item["powered"] for item in result["devices"]], [True, False])
        self.assertEqual(struct.unpack_from("=IHHII", sock.requests[1])[1:4],
                         (FAMILY, 0x305, 2))
        self.assertEqual(len(sock.requests), 2)

    def test_empty_device_dump_is_a_valid_empty_list(self):
        _, result, _ = self.run_tool(["list"], [family_reply(), done()])
        self.assertEqual(result, {"devices": []})

    def test_up_requests_ack_and_reads_back_the_selected_device(self):
        replies = [family_reply(), ack(2), device_reply(3) + ack(3)]
        sock, result, _ = self.run_tool(["up", "7"], replies)
        self.assertEqual(result["index"], 7)
        self.assertTrue(result["powered"])
        headers = [struct.unpack_from("=IHHII", request) for request in sock.requests]
        self.assertEqual([header[2] for header in headers], [5, 5, 5])
        self.assertEqual([header[3] for header in headers], [1, 2, 3])
        self.assertEqual([header[4] for header in headers], [PORT, PORT, PORT])
        self.assertEqual([request[16] for request in sock.requests], [3, 2, 1])
        for request in sock.requests[1:]:
            self.assertEqual(request[20:28], struct.pack("=HHI", 8, 1, 7))

    def test_single_reply_and_ack_can_arrive_in_either_order(self):
        family_data = family_reply()[:-36]
        replies = [ack(1, family=16), family_data, ack(2), ack(3), device_reply(3)]
        self.run_tool(["up", "7"], replies)

    def test_up_errors_and_timeout_never_report_success(self):
        for response in (ack(2, -errno.EIO), ack(2, -errno.EPERM),
                         ack(2, -errno.ENODEV), ack(2, -errno.EALREADY), socket.timeout()):
            with self.subTest(response=response):
                sock, _, _ = self.run_tool(["up", "7"], [family_reply(), response], success=False)
                self.assertEqual(len(sock.requests), 2)

    def test_stale_sequences_and_userspace_senders_cannot_acknowledge_up(self):
        for unrelated in (ack(1), ack(0), (ack(2), 0, (1234, 0))):
            with self.subTest(unrelated=unrelated):
                self.run_tool(["up", "7"], [family_reply(), unrelated], success=False)
        self.run_tool(["up", "7"], [family_reply(), ack(1), ack(2, -errno.EIO)], success=False)

    def test_ack_must_identify_the_original_request(self):
        for response in (ack(2, family=16), ack(2, original_sequence=1),
                         ack(2, request_size=24), ack(2, request_flags=1),
                         packet(2, 2, struct.pack("=i", 0)), ack(2, error=1)):
            with self.subTest(response=response):
                self.run_tool(["up", "7"], [family_reply(), response], success=False)

    def test_family_resolution_needs_both_reply_and_ack(self):
        family_data = family_reply()[:-36]
        for responses in ([family_data], [ack(1, family=16)], [ack(1, -errno.ENOENT, family=16)]):
            with self.subTest(responses=responses):
                self.run_tool(["list"], responses, success=False)

    def test_incomplete_or_interrupted_dump_is_rejected(self):
        partial = device_reply(2, flags=2)
        dump_ack = ack(2, request_size=20, request_flags=0x305)
        for responses in ([partial], [partial, dump_ack], [partial, done(error=-errno.EIO)],
                          [device_reply(2, flags=0x12), done()], [done(flags=0x12)],
                          [done(error=1)], [packet(3, 2)], [packet(4, 2)]):
            with self.subTest(responses=responses):
                self.run_tool(["list"], [family_reply(), *responses], success=False)

    def test_complete_datagram_is_checked_before_returning_success(self):
        error = ack(2, -errno.EIO, request_size=20, request_flags=0x305)
        for response in (done() + error, done() + b"x"):
            with self.subTest(response=response):
                self.run_tool(["list"], [family_reply(), response], success=False)
        self.run_tool(["up", "7"], [family_reply(), ack(2) + ack(2, -errno.EIO)], success=False)

    def test_malformed_and_truncated_datagrams_are_rejected(self):
        for response in (b"", b"x", bytes(16), struct.pack("=IHHII", 15, 16, 0, 1, PORT),
                         struct.pack("=IHHII", 32, 16, 0, 1, PORT),
                         (family_reply(), socket.MSG_TRUNC, (0, 0))):
            with self.subTest(response=response):
                self.run_tool(["list"], [response], success=False)

    def test_family_payload_must_be_well_formed_and_name_nfc(self):
        valid_id = attr(1, struct.pack("=H", FAMILY))
        for payload in (b"", struct.pack("=HH", 3, 1), struct.pack("=HH", 20, 1),
                        valid_id, valid_id + attr(2, b"other\0"),
                        attr(1, b"x") + attr(2, b"nfc\0"),
                        attr(1, struct.pack("=H", 16)) + attr(2, b"nfc\0"),
                        valid_id + valid_id + attr(2, b"nfc\0")):
            with self.subTest(payload=payload):
                response = reply(16, 1, 1, payload) + ack(1, family=16)
                self.run_tool(["list"], [response], success=False)

    def test_wrong_family_command_or_message_shape_is_rejected(self):
        for response in (reply(16, 1, 3, b""), packet(99, 1),
                         packet(16, 1, b"x"), packet(3, 1, struct.pack("=i", 0)),
                         reply(16, 1, 1, b"", flags=2)):
            with self.subTest(response=response):
                self.run_tool(["list"], [response], success=False)

    def test_up_requires_powered_readback_for_the_same_device(self):
        for readback in (device_reply(3, powered=0), device_reply(3, index=8),
                         device_reply(3) + device_reply(3), ack(3, -errno.ENODEV)):
            with self.subTest(readback=readback):
                replies = [family_reply(), ack(2), readback + ack(3)]
                self.run_tool(["up", "7"], replies, success=False)
        self.run_tool(["up", "7"], [family_reply(), ack(2), device_reply(3)], success=False)

    def test_invalid_device_attributes_are_rejected(self):
        for values in (device_values(powered=2), attr(1, b"x"),
                       device_values() + attr(1, struct.pack("=I", 8)),
                       attr(1, struct.pack("=I", 7)) + attr(2, b"missing-null"),
                       device_values() + struct.pack("=HH", 3, 99),
                       device_values() + struct.pack("=HH", 7, 99) + b"x"):
            with self.subTest(values=values):
                response = reply(FAMILY, 2, 1, values, 2) + done()
                self.run_tool(["list"], [family_reply(), response], success=False)

    def test_duplicate_device_indices_in_dump_are_rejected(self):
        batch = device_reply(2, flags=2) + device_reply(2, flags=2) + done()
        self.run_tool(["list"], [family_reply(), batch], success=False)

    def test_device_scalars_require_exact_sizes(self):
        values = {1: struct.pack("=I", 7), 2: b"nfc-test\0",
                  3: struct.pack("=I", 0x20), 12: b"\1"}
        for kind in (1, 3, 12):
            for invalid in (None, b"", values[kind] + b"\0"):
                with self.subTest(kind=kind, invalid=invalid):
                    changed = dict(values)
                    changed[kind] = invalid
                    payload = b"".join(attr(key, value) for key, value in changed.items()
                                       if value is not None)
                    response = reply(FAMILY, 2, 1, payload, 2) + done()
                    self.run_tool(["list"], [family_reply(), response], success=False)

    def test_unrelated_traffic_does_not_extend_request_deadline(self):
        sock = FakeSocket([ack(0)])
        client = nfc_genl.NfcClient(sock, 3)
        with patch.object(nfc_genl.time, "monotonic", side_effect=[0, 1, 4]):
            with self.assertRaises(TimeoutError):
                client.family_id()
        self.assertEqual(sock.timeouts, [3, 2])

    def test_cli_rejects_invalid_inputs_before_opening_socket(self):
        for arguments in ([], ["up"], ["up", "-1"], ["up", "4294967296"],
                          ["--timeout", "0", "list"], ["--timeout", "nan", "list"],
                          ["--timeout", "inf", "list"], ["up", "invalid"]):
            with self.subTest(arguments=arguments):
                with patch.object(nfc_genl.socket, "socket") as factory:
                    with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                        nfc_genl.main(arguments)
                self.assertEqual(raised.exception.code, 2)
                factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
