"""Explicit DNS resolver tests without external network access."""
from __future__ import annotations

import socket
import struct
import threading
import unittest

from acquisition.dns_resolver import normalize_dns_servers, resolve_with_servers


class DnsResolverTests(unittest.TestCase):
    def test_normalizes_ipv4_ipv6_and_ports(self):
        self.assertEqual(normalize_dns_servers('192.168.31.1, [::1]:53'),
                         (('192.168.31.1', 53), ('::1', 53)))
        with self.assertRaises(ValueError):
            normalize_dns_servers('not-an-ip')
        with self.assertRaises(ValueError):
            normalize_dns_servers('192.168.31.1:5353')

    def test_ip_literals_do_not_require_dns(self):
        self.assertEqual(resolve_with_servers('127.0.0.1', []), ('127.0.0.1',))
        self.assertEqual(resolve_with_servers('::1', []), ('::1',))

    def test_resolves_a_records_from_explicit_server(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listener.bind(('127.0.0.1', 0))
        listener.settimeout(0.1)
        stop = threading.Event()
        errors: list[Exception] = []

        def serve() -> None:
            try:
                for _ in range(16):
                    while not stop.is_set():
                        try:
                            packet, peer = listener.recvfrom(2048)
                            break
                        except socket.timeout:
                            continue
                    else:
                        return
                    query_id, flags, questions, _answers, _authority, _additional = struct.unpack(
                        '!HHHHHH', packet[:12])
                    offset = 12
                    while packet[offset]:
                        offset += 1 + packet[offset]
                    offset += 1
                    qtype, qclass = struct.unpack('!HH', packet[offset:offset + 4])
                    question = packet[12:offset + 4]
                    answer = b''
                    answer_count = 0
                    response_flags = 0x8180
                    if b'badflags' in packet:
                        response_flags = 0x0100
                    elif b'ipv6' in packet:
                        if qtype == 28:
                            answer = struct.pack('!HHHIH', 0xC00C, 28, 1, 60, 16) + socket.inet_pton(
                                socket.AF_INET6, '2001:db8::1')
                            answer_count = 1
                    elif b'alias' in packet:
                        cname = b'\x06target\x04test\x00'
                        answer = struct.pack('!HHHIH', 0xC00C, 5, 1, 60, len(cname)) + cname
                        answer_count = 1
                    elif qtype == 28:
                        response_flags = 0x8182
                    elif qtype == 1 and qclass == 1:
                        if b'badlength' in packet:
                            answer = struct.pack('!HHHIH', 0xC00C, 1, 1, 60, 16) + socket.inet_pton(
                                socket.AF_INET6, '::1')
                        else:
                            answer = struct.pack('!HHHIH', 0xC00C, 1, 1, 60, 4) + socket.inet_aton(
                                '93.184.216.34')
                        answer_count = 1
                    response_questions = 0 if b'malformed' in packet else questions
                    response = struct.pack('!HHHHHH', query_id, response_flags, response_questions,
                                           answer_count, 0, 0) + question + answer
                    listener.sendto(response, peer)
            except Exception as exc:  # pragma: no cover - test thread diagnostic
                errors.append(exc)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            server = ('127.0.0.1', listener.getsockname()[1])
            self.assertEqual(resolve_with_servers('example.test', [server], timeout=1),
                             ('93.184.216.34',))
            self.assertEqual(resolve_with_servers('alias.test', [server], timeout=1),
                             ('93.184.216.34',))
            self.assertEqual(resolve_with_servers('ipv6.test', [server], timeout=1),
                             ('2001:db8::1',))
            dead = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            dead.bind(('127.0.0.1', 0))
            dead_port = dead.getsockname()[1]
            dead.close()
            self.assertEqual(resolve_with_servers(
                'example.test', [('127.0.0.1', dead_port), server], timeout=0.1),
                ('93.184.216.34',))
            with self.assertRaises(OSError):
                resolve_with_servers('malformed.test', [server], timeout=1)
            with self.assertRaises(OSError):
                resolve_with_servers('badlength.test', [server], timeout=1)
            with self.assertRaises(OSError):
                resolve_with_servers('badflags.test', [server], timeout=1)
        finally:
            stop.set()
            thread.join(timeout=2)
            listener.close()
        self.assertEqual(errors, [])


if __name__ == '__main__':
    unittest.main()
