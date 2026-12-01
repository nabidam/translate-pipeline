"""Fallback DNS for hosts whose system resolver is intermittently dead.

The prod book host runs in WSL2; its NAT resolver (10.255.255.254)
intermittently black-holes (observed 2026-11-30 and 2026-12-01), which makes
every name unresolvable until a reboot. The daemon user cannot write
/etc/resolv.conf or /etc/hosts (root-owned, no sudo), and glibc does not
honor a RESOLV_CONF environment variable, so the only in-process lever is
the resolver itself.

:func:`install_dns_fallback` wraps ``socket.getaddrinfo``: the system
resolver is always tried first, and only when it fails (EAI_AGAIN /
EAI_NONAME / EAI_FAIL) do minimal A-record queries go straight to public
resolvers over UDP. When the system resolver is healthy the wrapper is a
plain pass-through (one extra function call, no I/O).

The wrapper is installed process-wide and idempotent; :func:`reset` restores
the original for tests.
"""

from __future__ import annotations

import logging
import random
import socket
import struct
import time

logger = logging.getLogger("dns_fallback")

DEFAULT_FALLBACK_SERVERS = ("8.8.8.8", "1.1.1.1")
_QUERY_TIMEOUT = 2.0
_FALLBACK_ERRNOS = {
    -2,  # EAI_NONAME
    -3,  # EAI_AGAIN
    -5,  # EAI_FAIL
}
_LOG_COOLDOWN_S = 60.0

_original_getaddrinfo = socket.getaddrinfo
_installed = False
_last_log: dict[str, float] = {}


def _encode_query(name: str) -> bytes:
    """Minimal DNS query: A record, recursion desired."""
    header = struct.pack(">HHHHHH", random.randrange(1, 65535), 0x0100, 1, 0, 0, 0)
    qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.rstrip(".").split("."))
    qname += b"\x00"
    return header + qname + struct.pack(">HH", 1, 1)  # QTYPE=A, QCLASS=IN


def _skip_name(data: bytes, pos: int) -> int:
    """Advance past a (possibly pointer-compressed) DNS name; return new pos.

    Raises ValueError on a truncated or malformed name (defence against
    hostile/corrupt responses)."""
    while True:
        if pos >= len(data):
            raise ValueError("truncated DNS name")
        ln = data[pos]
        if ln == 0:
            return pos + 1
        if ln & 0xC0 == 0xC0:  # compression pointer: fixed 2 bytes
            return pos + 2
        if ln > 63:
            raise ValueError("bad DNS label length")
        pos += 1 + ln


def _parse_a_records(data: bytes) -> list[str]:
    """Extract A-record IPs from a DNS response, following CNAMEs in the
    answer section (a CNAME + its A answer both appear there)."""
    if len(data) < 12:
        return []
    _id, flags, _qd, an, _ns, _ar = struct.unpack(">HHHHHH", data[:12])
    if not flags & 0x8000:  # QR bit: we got a query echo, not an answer
        return []
    pos = 12
    # Skip the question section (names + 4-byte QTYPE/QCLASS)
    for _ in range(_qd):
        pos = _skip_name(data, pos)
        pos += 4
    ips: list[str] = []
    for _ in range(an):
        pos = _skip_name(data, pos)
        rtype, _rclass, _ttl, rdlen = struct.unpack(">HHIH", data[pos : pos + 10])
        pos += 10
        if rtype == 1 and rdlen == 4:  # A record
            ips.append(".".join(str(b) for b in data[pos : pos + 4]))
        pos += rdlen
    return ips


def _query_a(
    name: str,
    servers=DEFAULT_FALLBACK_SERVERS,
    port: int = 53,
    timeout: float = _QUERY_TIMEOUT,
) -> list[str]:
    """Ask each server (in order) for the A records of ``name``; first
    answer wins. Any transport problem with one server moves to the next."""
    try:
        packet = _encode_query(name)
    except UnicodeError:
        return []
    for server in servers:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(timeout)
            try:
                s.sendto(packet, (server, port))
                data, _addr = s.recvfrom(4096)
            finally:
                s.close()
            ips = _parse_a_records(data)
            if ips:
                return ips
        except (OSError, ValueError):
            continue
    return []


def _note(host: str, detail: str) -> None:
    """Rate-limited WARNING so a sustained DNS outage does not spam the log."""
    now = time.monotonic()
    last = _last_log.get(host)
    if last is None or now - last >= _LOG_COOLDOWN_S:
        _last_log[host] = now
        logger.warning(f"system DNS unavailable for {host!r}; {detail}")


def install_dns_fallback(servers=DEFAULT_FALLBACK_SERVERS, resolver_port: int = 53) -> None:
    """Wrap ``socket.getaddrinfo`` so that when the system resolver fails,
    A records are fetched directly from ``servers`` over UDP.

    Idempotent: a second install is a no-op (use :func:`reset` to reinstall
    with different servers). IPv6-only requests are never faked (the fallback
    only produces A records); numeric hosts and IPv6 families pass through
    untouched. ``resolver_port`` is the UDP port of the fallback servers (53
    in production; an ephemeral port in tests).
    """
    global _installed
    if _installed:
        return
    _installed = True
    orig = _original_getaddrinfo

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        try:
            return orig(host, port, family, type, proto, flags)
        except socket.gaierror as e:
            if e.errno not in _FALLBACK_ERRNOS or family not in (
                socket.AF_UNSPEC,
                socket.AF_INET,
            ):
                raise
            name = str(host).split("%")[0]
            if not name or name.count(".") == 0 or all(
                c.isdigit() or c == ":" for c in name
            ):
                raise  # numeric / bare host: resolver failure is real
            try:
                ips = _query_a(name, servers, port=resolver_port)
            except Exception:
                raise e
            if not ips:
                _note(host, f"fallback resolvers {list(servers)} returned nothing; re-raising original error")
                raise
            if isinstance(port, int):
                p = port
            else:
                try:
                    p = int(port)
                except (TypeError, ValueError):
                    p = 0
            _note(host, f"fallback resolver answered {ips[0]} ({len(ips)} A record(s))")
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, p))
                for ip in ips
            ]

    socket.getaddrinfo = getaddrinfo


def reset() -> None:
    """Restore the original getaddrinfo (tests / reconfiguration)."""
    global _installed
    socket.getaddrinfo = _original_getaddrinfo
    _installed = False
