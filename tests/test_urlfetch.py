"""Regression suite for core/urlfetch.py — SSRF policy, redirects, limits, save_to.

Run:  .venv/bin/python tests/test_urlfetch.py
      PDFE_NET_TESTS=1 .venv/bin/python tests/test_urlfetch.py   # + real HTTPS smoke

Exit code 0 = all green.  No Qt, no display.  The suite never touches the real
network unless PDFE_NET_TESTS=1: DNS, TCP and TLS are all mocked, which is also
how the "no connection was attempted" assertions are possible.
"""

import io
import os
import socket
import ssl
import sys
import tempfile
import urllib.parse
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import fitz  # noqa: E402

from core.errors import CONTENT_WARNING  # noqa: E402
from core.urlfetch import fetch_pdf  # noqa: E402

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    mark = "✅" if condition else "❌"
    print(f"  {mark} {name}" + (f"  — {detail}" if detail and not condition else ""))


def skip(name, reason):
    RESULTS.append((name, True, f"skipped: {reason}"))
    print(f"  ⏭ {name}  — skipped ({reason})")


TMP = Path(tempfile.mkdtemp(prefix="pdfeverything_urlfetch_"))
PUBLIC_IP = "93.184.216.34"


# ── Fixtures ────────────────────────────────────────────────────


def make_pdf_bytes(pages=3, title="Test Title"):
    doc = fitz.open()
    for index in range(pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"page {index + 1} content", fontsize=12)
        page.insert_text((72, 100), "UNIQUE-NEEDLE", fontsize=10)
    if title:
        doc.set_metadata({"title": title})
    data = doc.tobytes(garbage=4, deflate=True)
    doc.close()
    return data


def make_encrypted_pdf_bytes():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "top secret", fontsize=12)
    data = doc.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="user", owner_pw="owner")
    doc.close()
    return data


PDF3 = make_pdf_bytes(3)
PDF25 = make_pdf_bytes(25, title=None)
PDF_ENCRYPTED = make_encrypted_pdf_bytes()


# ── Mock HTTP plumbing ──────────────────────────────────────────


def _addr_infos(ips, port):
    infos = []
    for ip in ips:
        if ":" in ip:
            infos.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0)))
        else:
            infos.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)))
    return infos


_REASONS = {200: "OK", 302: "Found", 403: "Forbidden", 404: "Not Found", 500: "Server Error"}


def http_response(status=200, headers=None, body=b"", auto_length=True):
    lines = [f"HTTP/1.1 {status} {_REASONS.get(status, 'OK')}"]
    fields = dict(headers or {})
    if auto_length and "Content-Length" not in fields and "Transfer-Encoding" not in fields:
        fields["Content-Length"] = str(len(body))
    for key, value in fields.items():
        lines.append(f"{key}: {value}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def chunked_response(body, headers=None, status=200):
    fields = {"Transfer-Encoding": "chunked"}
    fields.update(headers or {})
    payload = b"%X\r\n%s\r\n0\r\n\r\n" % (len(body), body) if body else b"0\r\n\r\n"
    return http_response(status, fields, payload)


class FakeSocket:
    """Just enough socket for http.client: sendall + makefile()."""

    def __init__(self, payload=b"", file_factory=None):
        self.payload = payload
        self.file_factory = file_factory
        self.sent = b""
        self.timeout = None
        self.closed = False

    def makefile(self, *args, **kwargs):
        if self.file_factory is not None:
            return self.file_factory()
        return io.BytesIO(self.payload)

    def sendall(self, data):
        self.sent += data

    def settimeout(self, value):
        self.timeout = value

    def close(self):
        self.closed = True

    def fileno(self):
        return -1


class TimeoutBodyFile(io.BytesIO):
    """Headers are readable; the body read raises TimeoutError."""

    def __init__(self, header_bytes):
        super().__init__(header_bytes)
        self._headers_end = len(header_bytes)

    def read(self, size=-1):
        if self.tell() >= self._headers_end:
            raise TimeoutError("simulated read timeout")
        return super().read(size)

    def read1(self, size=-1):
        return self.read(size)

    def flush(self):
        pass


class FakeSSLContext:
    def __init__(self, harness):
        self._harness = harness

    def wrap_socket(self, sock, server_hostname=None, **kwargs):
        self._harness.sni.append(server_hostname)
        return sock


class NetHarness:
    """Patches DNS + TCP + TLS and records every call.

    ``responses`` holds one raw HTTP response (bytes) or a :class:`FakeSocket`
    per expected TCP connection.  ``dns_sequence`` (if given) feeds the next
    ``getaddrinfo`` answer call-by-call — used to prove that a second lookup
    after validation never happens (DNS rebinding).
    """

    def __init__(self, responses, resolve=None, dns_sequence=None, connect_error=None):
        self.responses = list(responses)
        self.resolve = dict(resolve or {})
        self.dns_sequence = list(dns_sequence or [])
        self.connect_error = connect_error
        self.dns_calls = []
        self.connect_calls = []
        self.sni = []
        self.sockets = []
        self._next = 0

    def getaddrinfo(self, host, port, *args, **kwargs):
        self.dns_calls.append((host, port))
        if self.dns_sequence:
            value = self.dns_sequence.pop(0)
        else:
            value = self.resolve.get(host, [PUBLIC_IP])
        if isinstance(value, Exception):
            raise value
        return _addr_infos(value, port)

    def create_connection(self, address, timeout=None, *args, **kwargs):
        self.connect_calls.append((address, timeout))
        if self.connect_error is not None:
            raise self.connect_error
        if self._next >= len(self.responses):
            raise RuntimeError("unexpected extra network connection")
        item = self.responses[self._next]
        self._next += 1
        sock = item if isinstance(item, FakeSocket) else FakeSocket(item)
        self.sockets.append(sock)
        return sock

    def create_default_context(self, *args, **kwargs):
        return FakeSSLContext(self)

    def run(self, url, **kwargs):
        with patch("socket.getaddrinfo", self.getaddrinfo), \
                patch("socket.create_connection", self.create_connection), \
                patch("ssl.create_default_context", self.create_default_context):
            return fetch_pdf(url, **kwargs)


def problems_of(pairs):
    return "; ".join(f"{label}: {got!r}" for label, got in pairs if not got)


# ═══════════════════════════════════════════════════════════════
print("\n═══ 1. URL scheme / authority policy ═══")

h = NetHarness([])
bad_urls = [
    "http://example.com/a.pdf",
    "file:///etc/passwd",
    "ftp://example.com/a.pdf",
    "data:application/pdf;base64,JVBERi0xLjQK",
    "gopher://example.com/a.pdf",
    "example.com/a.pdf",
    "https:///missing-host.pdf",
]
runs = [h.run(url) for url in bad_urls]
check("reject non-https and malformed URLs",
      all(r.get("code") == "url_scheme" for r in runs),
      f"{[(u, r.get('code')) for u, r in zip(bad_urls, runs)]}")

h = NetHarness([])
userinfo_urls = [
    "https://user:pass@example.com/a.pdf",
    "https://user@example.com/a.pdf",
    "https://:pass@example.com/a.pdf",
]
runs = [h.run(url) for url in userinfo_urls]
check("reject URL userinfo (user:pass@host)", all(r.get("code") == "url_scheme" for r in runs),
      f"{[(u, r.get('code')) for u, r in zip(userinfo_urls, runs)]}")

h = NetHarness([])
port_urls = ["https://example.com:80/a.pdf",
             "https://example.com:8443/a.pdf",
             "https://example.com:8080/a.pdf"]
runs = [h.run(url) for url in port_urls]
check("reject explicit non-443 ports", all(r.get("code") == "url_blocked" for r in runs),
      f"{[(u, r.get('code')) for u, r in zip(port_urls, runs)]}")

# ═══════════════════════════════════════════════════════════════
print("\n═══ 2. Address policy (SSRF) ═══")

address_cases = {
    "https://loopback.example/a.pdf": ["127.0.0.1"],
    "https://rfc1918-10.example/a.pdf": ["10.1.2.3"],
    "https://rfc1918-172.example/a.pdf": ["172.16.5.5"],
    "https://rfc1918-192.example/a.pdf": ["192.168.1.20"],
    "https://cgnat.example/a.pdf": ["100.64.0.7"],
    "https://imds.example/a.pdf": ["169.254.169.254"],
    "https://zero.example/a.pdf": ["0.0.0.0"],
    "https://v6-loopback.example/a.pdf": ["::1"],
    "https://v6-unspecified.example/a.pdf": ["::"],
    "https://v6-local.example/a.pdf": ["fd00::1234"],
    "https://v6-linklocal.example/a.pdf": ["fe80::1234"],
    "https://mapped-loopback.example/a.pdf": ["::ffff:127.0.0.1"],
    "https://mapped-public.example/a.pdf": ["::ffff:93.184.216.34"],
    "https://mixed.example/a.pdf": [PUBLIC_IP, "10.0.0.1"],
    "https://127.0.0.1/literal.pdf": ["127.0.0.1"],
    "https://169.254.169.254/latest/meta-data/": ["169.254.169.254"],
    "https://[::1]/literal.pdf": ["::1"],
}
h = NetHarness([])
h.resolve = {urllib.parse.urlsplit(url).hostname: ips for url, ips in address_cases.items()}
failure_rows = []
for url in address_cases:
    result = h.run(url)
    if result.get("code") != "url_blocked":
        failure_rows.append((url, result.get("code")))
check("reject loopback / private / IMDS / IPv6-local / IPv4-mapped / mixed answers",
      not failure_rows, str(failure_rows))

# ═══════════════════════════════════════════════════════════════
print("\n═══ 3. DNS + fail-closed behaviour ═══")

h_dns = NetHarness([])
h_dns.resolve = {
    "nxdomain.example": socket.gaierror(-2, "Name or service not known"),
    "empty-answer.example": [],
}
dns_runs = [h_dns.run("https://nxdomain.example/a.pdf"),
            h_dns.run("https://empty-answer.example/a.pdf")]

h_reject = NetHarness([])
h_reject.resolve = {"127.0.0.1": ["127.0.0.1"], "internal.example": ["10.0.0.5"]}
for url in ("http://example.com/a.pdf",
            "https://user:pass@example.com/a.pdf",
            "https://example.com:8443/a.pdf",
            "https://127.0.0.1/a.pdf",
            "https://internal.example/a.pdf"):
    h_reject.run(url)

check("DNS failure -> dns_error and rejected URLs never connect",
      all(r.get("code") == "dns_error" for r in dns_runs)
      and h_reject.connect_calls == [],
      f"dns_codes={[r.get('code') for r in dns_runs]} "
      f"connections={h_reject.connect_calls}")

# ═══════════════════════════════════════════════════════════════
print("\n═══ 4. Successful fetch (mocked public host) ═══")

SUCCESS_URL = "https://example.com:443/docs/report.pdf"
h = NetHarness([http_response(200, {"Content-Type": "application/pdf; charset=binary"}, PDF3)])
res = h.run(SUCCESS_URL, pages="1-3")
problems = []
problems.append(("success", res.get("success") is True))
problems.append(("url", res.get("url") == SUCCESS_URL))
problems.append(("final_url", res.get("final_url") == SUCCESS_URL))
problems.append(("bytes", res.get("bytes") == len(PDF3)))
problems.append(("content_type", res.get("content_type") == "application/pdf"))
problems.append(("pages", res.get("pages") == 3))
problems.append(("title", res.get("title") == "Test Title"))
problems.append(("saved_to", res.get("saved_to") is None))
problems.append(("cache_written", res.get("cache_written") is False))
problems.append(("content_warning", res.get("content_warning") == CONTENT_WARNING))
problems.append(("pages_text pages", [p["page"] for p in res.get("pages_text", [])] == [1, 2, 3]))
problems.append(("pages_text text", all("content" in p["text"] for p in res.get("pages_text", []))))
problems.append(("dns once", h.dns_calls == [("example.com", 443)]))
problems.append(("pinned address", h.connect_calls[0][0] == (PUBLIC_IP, 443)))
problems.append(("sni hostname", h.sni == ["example.com"]))
check("public https fetch succeeds with the documented fields",
      all(ok for _, ok in problems),
      problems_of(problems))

h = NetHarness([http_response(200, {"Content-Type": "application/pdf"}, PDF3)])
res = h.run("https://example.com/pages.pdf", pages="2-3")
selected = [p["page"] for p in res.get("pages_text", [])]
texts = " ".join(p["text"] for p in res.get("pages_text", []))
check("pages argument selects 1-based pages", selected == [2, 3]
      and "page 2 content" in texts and "page 3 content" in texts
      and "page 1 content" not in texts,
      f"pages={selected} texts={texts[:120]!r}")

h = NetHarness([http_response(200, {"Content-Type": "application/pdf"}, PDF25)])
res = h.run("https://example.com/long.pdf", pages="all")
pages_text = res.get("pages_text", [])
check("pages='all' is capped at 20 pages and flagged",
      res.get("success") is True and len(pages_text) == 20
      and res.get("pages") == 25 and res.get("pages_truncated") is True
      and pages_text[0]["page"] == 1 and pages_text[-1]["page"] == 20,
      f"len={len(pages_text)} pages={res.get('pages')} "
      f"truncated={res.get('pages_truncated')}")

h1 = NetHarness([http_response(200, {"Content-Type": "application/octet-stream"}, PDF3)])
h2 = NetHarness([http_response(200, {"Content-Type": "text/plain"}, PDF3)])
res_octet = h1.run("https://example.com/octet.pdf", pages="1")
res_sniff = h2.run("https://example.com/sniff.pdf", pages="1")
check("octet-stream and %PDF- payload sniffing are accepted",
      res_octet.get("success") is True and res_sniff.get("success") is True,
      f"octet={res_octet.get('code')} sniff={res_sniff.get('code')}")

# ═══════════════════════════════════════════════════════════════
print("\n═══ 5. DNS rebinding defence ═══")

h = NetHarness(
    [http_response(200, {"Content-Type": "application/pdf"}, PDF3)],
    dns_sequence=[[PUBLIC_IP], ["127.0.0.1"]],
)
res = h.run("https://rebind.example/paper.pdf", pages="1")
request_bytes = h.sockets[0].sent if h.sockets else b""
problems = []
problems.append(("success", res.get("success") is True))
problems.append(("resolved exactly once", len(h.dns_calls) == 1))
problems.append(("connected to validated IP", h.connect_calls[0][0] == (PUBLIC_IP, 443)))
problems.append(("Host header is the hostname", b"Host: rebind.example" in request_bytes))
problems.append(("request path", b"GET /paper.pdf HTTP/1.1" in request_bytes))
problems.append(("TLS SNI is the hostname", h.sni == ["rebind.example"]))
check("connection is pinned to the validated IP (DNS rebinding)",
      all(ok for _, ok in problems),
      problems_of(problems))

# ═══════════════════════════════════════════════════════════════
print("\n═══ 6. Redirects ═══")

h = NetHarness(
    [http_response(302, {"Location": "https://internal.example/secret.pdf"})],
    resolve={"example.com": [PUBLIC_IP], "internal.example": ["10.1.2.3"]},
)
res = h.run("https://example.com/start.pdf")
check("redirect to a private address is blocked",
      res.get("code") == "url_blocked" and len(h.connect_calls) == 1
      and [host for host, _ in h.dns_calls] == ["example.com", "internal.example"],
      f"code={res.get('code')} connections={h.connect_calls} dns={h.dns_calls}")

h = NetHarness([http_response(302, {"Location": "http://example.com/plain.pdf"})])
res = h.run("https://example.com/start.pdf")
check("https -> http redirect downgrade is rejected",
      res.get("code") == "url_scheme" and len(h.connect_calls) == 1,
      f"code={res.get('code')} connections={h.connect_calls}")

h = NetHarness([http_response(302, {"Location": f"/hop{i + 1}.pdf"}) for i in range(6)])
res = h.run("https://example.com/start.pdf")
check("more than 5 redirects -> http_error",
      res.get("code") == "http_error" and len(h.connect_calls) == 6,
      f"code={res.get('code')} connections={len(h.connect_calls)}")

h = NetHarness([
    http_response(302, {"Location": "/final.pdf"}),
    http_response(200, {"Content-Type": "application/pdf"}, PDF3),
])
res = h.run("https://example.com/start.pdf", pages="1")
check("redirect to a public https URL succeeds and reports final_url",
      res.get("success") is True
      and res.get("final_url") == "https://example.com/final.pdf"
      and res.get("pages") == 3
      and [host for host, _ in h.dns_calls] == ["example.com", "example.com"],
      f"code={res.get('code')} final_url={res.get('final_url')} dns={h.dns_calls}")

# ═══════════════════════════════════════════════════════════════
print("\n═══ 7. Size limits and content validation ═══")

h = NetHarness([http_response(
    200, {"Content-Type": "application/pdf", "Content-Length": str(2 * 1024 * 1024)}, b"")])
res = h.run("https://example.com/huge.pdf", max_mb=1)
check("Content-Length over the limit -> url_too_large", res.get("code") == "url_too_large",
      str(res.get("code")))

h = NetHarness([chunked_response(b"X" * (1200 * 1024), {"Content-Type": "application/pdf"})])
res = h.run("https://example.com/chunked.pdf", max_mb=1)
check("chunked stream over the limit -> url_too_large", res.get("code") == "url_too_large",
      str(res.get("code")))

h = NetHarness([http_response(
    200, {"Content-Type": "application/pdf"}, b"X" * (1200 * 1024), auto_length=False)])
res = h.run("https://example.com/unbounded.pdf", max_mb=1)
check("body without Content-Length is truncated at the limit -> url_too_large",
      res.get("code") == "url_too_large", str(res.get("code")))

h1 = NetHarness([http_response(200, {"Content-Type": "text/html"}, b"<html>not a pdf</html>")])
h2 = NetHarness([http_response(200, {}, b"plain text, no magic")])
res1 = h1.run("https://example.com/page.html")
res2 = h2.run("https://example.com/blob")
check("non-PDF response -> not_pdf",
      res1.get("code") == "not_pdf" and res2.get("code") == "not_pdf",
      f"{res1.get('code')} / {res2.get('code')}")

status_codes = []
for status in (403, 404, 500):
    harness = NetHarness([http_response(status, {}, b"error")])
    status_codes.append(harness.run("https://example.com/status.pdf").get("code"))
check("only HTTP 200 is accepted", status_codes == ["http_error"] * 3, str(status_codes))

h = NetHarness([http_response(200, {"Content-Type": "application/pdf"}, PDF3)])
res = h.run("https://example.com/bad-pages.pdf", pages="abc")
check("invalid pages value -> invalid_pages", res.get("code") == "invalid_pages",
      str(res.get("code")))

h1 = NetHarness([http_response(200, {"Content-Type": "application/pdf"}, PDF_ENCRYPTED)])
h2 = NetHarness([http_response(200, {"Content-Type": "application/pdf"}, b"garbage-not-a-pdf")])
res_enc = h1.run("https://example.com/locked.pdf", pages="1")
res_bad = h2.run("https://example.com/corrupt.pdf", pages="1")
check("encrypted / corrupt PDF are rejected",
      res_enc.get("code") == "encrypted_pdf" and res_bad.get("code") == "invalid_pdf",
      f"{res_enc.get('code')} / {res_bad.get('code')}")

# ═══════════════════════════════════════════════════════════════
print("\n═══ 8. save_to (explicit only, atomic, 0644) ═══")

save_dir = TMP / "save_case" / "nested"
target = save_dir / "saved.pdf"
h = NetHarness([http_response(200, {"Content-Type": "application/pdf"}, PDF3)])
res_save = h.run("https://example.com/save.pdf", save_to=str(target), pages="1")
problems = []
problems.append(("success", res_save.get("success") is True))
problems.append(("saved_to absolute", bool(res_save.get("saved_to"))
                 and Path(res_save["saved_to"]).is_absolute()))
problems.append(("saved_to value", res_save.get("saved_to") == str(target.resolve())))
problems.append(("file exists", target.exists()))
problems.append(("file bytes", target.exists() and target.read_bytes() == PDF3))
# POSIX permission bits only; Windows cannot represent 0644 via os.chmod.
problems.append(("mode 0644", target.exists()
                 and (os.name == "nt" or (target.stat().st_mode & 0o777) == 0o644)))
problems.append(("cache_written", res_save.get("cache_written") is False))

no_write_before = set(TMP.rglob("*"))
h2 = NetHarness([http_response(200, {"Content-Type": "application/pdf"}, PDF3)])
res_mem = h2.run("https://example.com/memory.pdf", pages="1")
no_write_after = set(TMP.rglob("*"))
problems.append(("no implicit write", res_mem.get("saved_to") is None
                 and no_write_before == no_write_after))

fail_dir = TMP / "failure_case"
fail_dir.mkdir(parents=True)
with patch("os.replace", side_effect=OSError("simulated replace failure")):
    h3 = NetHarness([http_response(200, {"Content-Type": "application/pdf"}, PDF3)])
    res_fail = h3.run("https://example.com/fail.pdf", save_to=str(fail_dir / "out.pdf"))
problems.append(("write error code", res_fail.get("code") == "write_error"))
problems.append(("temp file cleaned", list(fail_dir.iterdir()) == []))
problems.append(("no partial target", not (fail_dir / "out.pdf").exists()))
check("save_to writes atomically with 0644, never writes unless asked",
      all(ok for _, ok in problems),
      problems_of(problems))

# ═══════════════════════════════════════════════════════════════
print("\n═══ 9. Timeouts, network errors, max_mb clamp ═══")

header_only = b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n\r\n"
timeout_socket = FakeSocket(header_only, file_factory=lambda: TimeoutBodyFile(header_only))
h = NetHarness([timeout_socket])
res_timeout = h.run("https://example.com/slow.pdf")
network_codes = []
for error in (ssl.SSLError("certificate verify failed"), OSError("connection refused")):
    harness = NetHarness([], connect_error=error)
    network_codes.append(harness.run("https://example.com/down.pdf").get("code"))
check("read timeout -> url_timeout; connect/TLS failure -> http_error",
      res_timeout.get("code") == "url_timeout"
      and network_codes == ["http_error", "http_error"],
      f"timeout={res_timeout.get('code')} network={network_codes}")

# upper clamp: 250 MiB declared against a huge max_mb must still be rejected
h = NetHarness([http_response(
    200, {"Content-Type": "application/pdf", "Content-Length": str(250 * 1024 * 1024)}, b"")])
res_big = h.run("https://example.com/big.pdf", max_mb=10 ** 9)
# lower clamp: max_mb=0 becomes 1 MiB, so a small real PDF still succeeds
h = NetHarness([http_response(200, {"Content-Type": "application/pdf"}, PDF3)])
res_small = h.run("https://example.com/small.pdf", max_mb=0, pages="1")
check("max_mb is clamped to [1, 200]",
      res_big.get("code") == "url_too_large" and res_small.get("success") is True,
      f"upper={res_big.get('code')} lower={res_small.get('code')}")

# ═══════════════════════════════════════════════════════════════
print("\n═══ 10. Real network smoke (opt-in) ═══")

SMOKE_URL = "https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf"
if os.environ.get("PDFE_NET_TESTS") == "1":
    smoke = fetch_pdf(SMOKE_URL, pages="1")
    check("real public HTTPS fetch smoke", smoke.get("success") is True
          and smoke.get("cache_written") is False
          and smoke.get("saved_to") is None
          and smoke.get("pages_text")
          and smoke.get("content_type") == "application/pdf",
          str(smoke)[:300])
else:
    skip("real public HTTPS fetch smoke", "set PDFE_NET_TESTS=1")

# ═══════════════════════════════════════════════════════════════
passed = sum(1 for _, ok, _ in RESULTS if ok)
total = len(RESULTS)
skipped = sum(1 for _, ok, detail in RESULTS if ok and str(detail).startswith("skipped:"))
print("\n" + "=" * 56)
print(f"  {passed}/{total} passed" + (f"  ({skipped} skipped)" if skipped else "")
      + (" ✅" if passed == total else " ❌"))
print("=" * 56)
for name, ok, detail in RESULTS:
    if not ok:
        print(f"  FAILED: {name} — {detail}")
sys.exit(0 if passed == total else 1)
