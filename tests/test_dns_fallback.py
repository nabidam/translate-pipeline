"""Tests for dns_fallback: DNS packet codec, the getaddrinfo wrapper, and a
full end-to-end fallback against a fake UDP resolver on loopback."""

import socket
import struct
import threading

import pytest

import dns_fallback


@pytest.fixture(autouse=True)
def _clean_wrapper():
    dns_fallback.reset()
    yield
    dns_fallback.reset()


# -- packet codec ------------------------------------------------------------

def test_encode_query_shape():
    q = dns_fallback._encode_query("api.openai.com")
    _qid, flags, qd, an, ns, ar = struct.unpack(">HHHHHH", q[:12])
    assert flags == 0x0100  # RD set, not a response
    assert (qd, an, ns, ar) == (1, 0, 0, 0)
    assert q[12:] == b"\x03api\x06openai\x03com\x00" + struct.pack(">HH", 1, 1)


def _dns_response(question: bytes, answers: list[bytes]) -> bytes:
    header = struct.pack(">HHHHHH", 0x1234, 0x8180, 1, len(answers), 0, 0)
    return header + question + struct.pack(">HH", 1, 1) + b"".join(answers)


def test_parse_a_records_follows_cname_in_answer_section():
    question = b"\x03api\x06openai\x03com\x00"
    cname = (
        b"\xc0\x0c"  # pointer to the question name
        + struct.pack(">HHIH", 5, 1, 0, 15)
        + b"\x05alias\x07example\x00"
    )
    a_record = b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 0, 4) + socket.inet_aton("93.184.216.34")
    data = _dns_response(question, [cname, a_record])
    assert dns_fallback._parse_a_records(data) == ["93.184.216.34"]


def test_parse_rejects_query_echo_and_short_buffers():
    header = struct.pack(">HHHHHH", 1, 0x0100, 1, 0, 0, 0)  # QR bit not set
    assert dns_fallback._parse_a_records(header) == []
    assert dns_fallback._parse_a_records(b"\x00\x01") == []


def test_parse_malformed_name_raises():
    # A label-length byte > 63 must raise (bad length), and an out-of-buffer
    # scan must raise (truncated) — corrupt/hostile response defence.
    bad = struct.pack(">HHHHHH", 1, 0x8180, 1, 1, 0, 0) + b"\x45x"
    with pytest.raises(ValueError):
        dns_fallback._parse_a_records(bad)
    short = struct.pack(">HHHHHH", 1, 0x8180, 1, 1, 0, 0) + b"\x03abc"
    with pytest.raises(ValueError):
        dns_fallback._parse_a_records(short)


# -- wrapper behaviour --------------------------------------------------------

def _force_system_failure(monkeypatch):
    def raiser(*args, **kwargs):
        raise socket.gaierror(-3, "Temporary failure in name resolution")

    # The wrapper captures _original_getaddrinfo at install time.
    monkeypatch.setattr(dns_fallback, "_original_getaddrinfo", raiser)


def test_passthrough_when_system_dns_healthy(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("fallback must not run when system DNS succeeds")

    monkeypatch.setattr(dns_fallback, "_query_a", boom)
    dns_fallback.install_dns_fallback()
    result = socket.getaddrinfo("localhost", 443)
    assert result and result[0][4][1] == 443


def test_fallback_not_used_for_ipv6_family(monkeypatch):
    _force_system_failure(monkeypatch)
    dns_fallback.install_dns_fallback()
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("api.openai.com", 443, family=socket.AF_INET6)


def test_fallback_not_used_for_numeric_host(monkeypatch):
    _force_system_failure(monkeypatch)

    def boom(*args, **kwargs):
        raise AssertionError("numeric hosts must not hit the fallback")

    monkeypatch.setattr(dns_fallback, "_query_a", boom)
    dns_fallback.install_dns_fallback()
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("162.159.140.245", 443)


def test_original_error_reraised_when_fallback_empty(monkeypatch):
    _force_system_failure(monkeypatch)
    monkeypatch.setattr(dns_fallback, "_query_a", lambda *a, **k: [])
    dns_fallback.install_dns_fallback()
    with pytest.raises(socket.gaierror) as excinfo:
        socket.getaddrinfo("api.openai.com", 443)
    assert excinfo.value.errno == -3


# -- full path: fake UDP resolver on loopback --------------------------------

def _serve_one_query(sock, ip):
    data, addr = sock.recvfrom(4096)
    # Echo the ORIGINAL (length-prefixed) question + QTYPE/QCLASS back, as a
    # real server does.
    pos = 12
    while data[pos] != 0:
        ln = data[pos]
        pos += 1 + ln
    pos += 1  # trailing zero
    question = data[12 : pos + 4]  # name + QTYPE + QCLASS
    answer = b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 0, 4) + socket.inet_aton(ip)
    header = struct.pack(">HHHHHH", 0x1234, 0x8180, 1, 1, 0, 0)
    sock.sendto(header + question + answer, addr)


def test_full_path_fallback_via_udp(monkeypatch):
    ip = "203.0.113.7"
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.settimeout(5)
    t = threading.Thread(target=_serve_one_query, args=(server, ip), daemon=True)
    t.start()

    _force_system_failure(monkeypatch)
    dns_fallback.install_dns_fallback(servers=("127.0.0.1",), resolver_port=port)
    try:
        result = socket.getaddrinfo("api.openai.com", 443)
    finally:
        t.join(timeout=6)
        server.close()

    assert result
    assert result[0][0] == socket.AF_INET
    assert result[0][4] == (ip, 443)
