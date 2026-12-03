"""Small explicit DNS resolver for environments whose system DNS returns fake-IP.

The resolver only answers address lookups. It does not open HTTP connections and
does not weaken the egress proxy: every returned address is still checked by the
existing public-address policy before a TCP connection is made.
"""
from __future__ import annotations

import ipaddress
import os
import random
import socket
import struct
from typing import Callable, Iterable, Sequence

_A = 1
_AAAA = 28
_CNAME = 5


def _split_server(raw: str) -> tuple[str, int]:
    text = str(raw).strip()
    if text.startswith('['):
        end = text.find(']')
        if end < 0:
            raise ValueError(f'DNS server 非法: {raw!r}')
        host = text[1:end]
        rest = text[end + 1:]
        if rest and not rest.startswith(':'):
            raise ValueError(f'DNS server 非法: {raw!r}')
        port = int(rest[1:]) if rest else 53
    else:
        try:
            ipaddress.ip_address(text)
            host, port = text, 53
        except ValueError:
            host, separator, port_text = text.rpartition(':')
            if not separator or not port_text.isdigit():
                raise ValueError(f'DNS server 非法: {raw!r}')
            port = int(port_text)
    ipaddress.ip_address(host)
    if port != 53:
        raise ValueError(f'DNS server 仅支持 53 端口: {raw!r}')
    return host, port


def normalize_dns_servers(value: str | Sequence[str] | None) -> tuple[tuple[str, int], ...]:
    if value is None:
        return ()
    items: Iterable[str]
    if isinstance(value, str):
        items = [item for item in value.replace(',', ' ').split() if item]
    else:
        items = value
    servers: list[tuple[str, int]] = []
    for raw in items:
        server = _split_server(str(raw))
        if server not in servers:
            servers.append(server)
    return tuple(servers)


def _encode_name(name: str) -> bytes:
    labels = name.rstrip('.').split('.')
    if not name or len(name) > 253 or any(not label or len(label) > 63 for label in labels):
        raise ValueError('DNS hostname 非法')
    try:
        labels = [item.encode('ascii') for item in labels]
    except UnicodeEncodeError as exc:
        raise ValueError('DNS hostname 必须是 ASCII') from exc
    return b''.join(bytes([len(label)]) + label for label in labels) + b'\x00'


def _skip_name(packet: bytes, offset: int) -> int:
    for _ in range(128):
        if offset >= len(packet):
            raise ValueError('DNS name 越界')
        length = packet[offset]
        if length & 0xC0 == 0xC0:
            return offset + 2
        if length == 0:
            return offset + 1
        offset += 1 + length
    raise ValueError('DNS name 过长')


def _read_name(packet: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    end: int | None = None
    for _ in range(128):
        if offset >= len(packet):
            raise ValueError('DNS name 越界')
        length = packet[offset]
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(packet):
                raise ValueError('DNS compression pointer 越界')
            pointer = ((length & 0x3F) << 8) | packet[offset + 1]
            if end is None:
                end = offset + 2
            offset = pointer
            continue
        if length == 0:
            if end is None:
                end = offset + 1
            return '.'.join(labels), end
        offset += 1
        if offset + length > len(packet):
            raise ValueError('DNS label 越界')
        labels.append(packet[offset:offset + length].decode('ascii'))
        offset += length
    raise ValueError('DNS name 过长')


def _query(host: str, qtype: int, server: tuple[str, int], timeout: float) -> tuple[list[str], list[str]]:
    query_id = random.randrange(0, 65536)
    header = struct.pack('!HHHHHH', query_id, 0x0100, 1, 0, 0, 0)
    packet = header + _encode_name(host) + struct.pack('!HH', qtype, 1)
    family = socket.AF_INET6 if ':' in server[0] else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(packet, server)
        response, peer = sock.recvfrom(65535)
    if (ipaddress.ip_address(peer[0]) != ipaddress.ip_address(server[0])
            or peer[1] != server[1]):
        raise ValueError('DNS response 来源不匹配')
    if len(response) < 12:
        raise ValueError('DNS response 过短')
    response_id, flags, questions, answers, authorities, additionals = struct.unpack(
        '!HHHHHH', response[:12])
    if response_id != query_id:
        raise ValueError('DNS response id 不匹配')
    if not flags & 0x8000 or flags & 0x7800:
        raise ValueError('DNS response flags 非法')
    if questions != 1:
        raise ValueError('DNS question count 必须为 1')
    if flags & 0x0200:
        raise ValueError('DNS response 被截断')
    if flags & 0x000F:
        raise ValueError(f'DNS rcode={flags & 0x000F}')
    offset = 12
    for _ in range(questions):
        question_name, offset = _read_name(response, offset)
        if offset + 4 > len(response):
            raise ValueError('DNS question 越界')
        question_type, question_class = struct.unpack('!HH', response[offset:offset + 4])
        offset += 4
        if (question_name.lower() != host.rstrip('.').lower()
                or question_type != qtype or question_class != 1):
            raise ValueError('DNS question 不匹配')
    addresses: list[str] = []
    aliases: list[str] = []
    for _ in range(answers):
        _, offset = _read_name(response, offset)
        if offset + 10 > len(response):
            raise ValueError('DNS answer header 越界')
        rtype, rclass, _ttl, length = struct.unpack('!HHIH', response[offset:offset + 10])
        offset += 10
        end = offset + length
        if end > len(response):
            raise ValueError('DNS answer data 越界')
        if rclass == 1 and rtype in (_A, _AAAA):
            expected_length = 4 if rtype == _A else 16
            if length != expected_length:
                raise ValueError('DNS address rdata 长度不匹配')
            addresses.append(str(ipaddress.ip_address(response[offset:end])))
        elif rclass == 1 and rtype == _CNAME:
            alias, _ = _read_name(response, offset)
            aliases.append(alias)
        offset = end
    return addresses, aliases


def resolve_with_servers(host: str, servers: Sequence[tuple[str, int]], *,
                         timeout: float = 3.0) -> tuple[str, ...]:
    try:
        return (str(ipaddress.ip_address(host)),)
    except ValueError:
        pass
    if not servers:
        raise ValueError('DNS servers 不能为空')
    last_error: Exception | None = None
    for server in servers:
        addresses: list[str] = []
        try:
            pending = [host]
            seen: set[str] = set()
            while pending and len(seen) < 8:
                name = pending.pop(0)
                if name in seen:
                    continue
                seen.add(name)
                for qtype in (_A, _AAAA):
                    try:
                        found, aliases = _query(name, qtype, server, timeout)
                    except (OSError, ValueError, struct.error) as exc:
                        last_error = exc
                        continue
                    for address in found:
                        if address not in addresses:
                            addresses.append(address)
                    for alias in aliases:
                        if alias not in seen and alias not in pending:
                            pending.append(alias)
        except (OSError, ValueError, struct.error) as exc:
            last_error = exc
            continue
        if addresses:
            return tuple(addresses)
    raise OSError(f'DNS lookup failed for {host}: {last_error or "no addresses"}')


def resolver_from_env() -> Callable[[str], tuple[str, ...]] | None:
    servers = normalize_dns_servers(os.environ.get('V4_DNS_SERVERS'))
    if not servers:
        return None

    def resolve(host: str) -> tuple[str, ...]:
        return resolve_with_servers(host, servers)

    return resolve
