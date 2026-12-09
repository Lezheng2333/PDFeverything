"""HTTPS-only PDF fetcher with SSRF / DNS-rebinding defences (v2.1.0).

Public API::

    fetch_pdf(url, pages="1-3", save_to=None, max_mb=50) -> dict

Security model (docs/TASK_DEEP_READ_AND_SECURE_EDIT.md §6.5, §8 items 7/8/13/15):

* ``https`` only, no userinfo, explicit port must be ``443``;
* every address returned by the single ``getaddrinfo`` call for a hop must be
  globally routable (plus an explicit private / loopback / link-local / CGNAT /
  IPv6-local / IPv4-mapped deny-list);
* the TCP connection is pinned to that already-validated IP (a second DNS
  lookup inside ``connect()`` is exactly the DNS-rebinding hole), while the
  ``Host`` header + TLS SNI / certificate check keep using the hostname;
* redirects are followed manually, at most 5 hops, re-validating scheme, host,
  port and every address on every hop; no https -> http downgrade;
* only HTTP 200 is accepted; ``Content-Length`` and streamed bytes are both
  bounded; non-PDF responses are rejected;
* nothing is written to disk unless the caller passes ``save_to``; that path
  is written through a same-directory ``mkstemp`` + ``os.replace`` and chmod
  0644; failures remove the temporary file;
* proxy environment variables are deliberately ignored (``http.client``
  connects directly), because an HTTP proxy would bypass the IP validation.

``core`` modules must not print: diagnostics go through :mod:`logging`.
"""

from __future__ import annotations

import http.client
import ipaddress
import logging
import os
import socket
import ssl
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import fitz

from core.errors import CONTENT_WARNING, PdfeError, error, ok
from core.utils import ensure_output_dir, parse_page_ranges

logger = logging.getLogger(__name__)

# Network policy constants — tests monkeypatch these; do not inline them.
CONNECT_TIMEOUT = 20.0
READ_TIMEOUT = 20.0
MAX_REDIRECTS = 5
ALLOWED_PORT = 443

# Size policy: max_mb is clamped into [1, 200] (docs §6.5).
DEFAULT_MAX_MB = 50
MIN_MAX_MB = 1
MAX_MAX_MB = 200

# ``pages="all"`` is capped so one call cannot return an unbounded document.
MAX_ALL_PAGES = 20
SNIFF_BYTES = 1024
READ_CHUNK = 64 * 1024

USER_AGENT = "PDFeverything/2.1.0"
_REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/pdf,*/*;q=0.5",
    "Connection": "close",
}

_PDF_MEDIA_TYPES = frozenset({"application/pdf", "application/octet-stream"})
_ALL_PAGES_SPECS = frozenset({"all", "*", "全部", "所有"})
_PDF_MAGIC = b"%PDF-"

# Explicit deny-list on top of ``ipaddress.is_global``: the task book requires
# these networks even if a future Python changes the classification.
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "127.0.0.0/8",      # loopback
        "10.0.0.0/8",       # RFC 1918
        "172.16.0.0/12",    # RFC 1918
        "192.168.0.0/16",   # RFC 1918
        "100.64.0.0/10",    # carrier-grade NAT
        "169.254.0.0/16",   # link local / cloud IMDS
        "0.0.0.0/8",        # "this network"
        "::1/128",          # IPv6 loopback
        "::/128",           # IPv6 unspecified
        "fc00::/7",         # IPv6 unique local
        "fe80::/10",        # IPv6 link local
    )
)


# ── Address validation ───────────────────────────────────────────


def _is_public_address(ip) -> bool:
    """True only for globally routable unicast addresses.

    ``is_global`` alone is not enough for this project's spec, so the explicit
    deny-list and the IPv4-mapped IPv6 case are checked first.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        # ::ffff:127.0.0.1 is loopback wearing an IPv6 costume.
        return False
    if (ip.is_unspecified or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved):
        return False
    for network in _BLOCKED_NETWORKS:
        if network.version == ip.version and ip in network:
            return False
    return bool(ip.is_global)


def _resolve_public_ip(host: str) -> str:
    """Resolve ``host`` once and require *every* answer to be public.

    Returns the first validated address.  The same resolution result is what
    ``_PinnedHTTPSConnection`` dials, so the address that was checked is the
    address that gets connected to.
    """
    try:
        infos = socket.getaddrinfo(host, ALLOWED_PORT, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise PdfeError(
            "dns_error",
            f"DNS resolution failed for {host!r}: {exc}",
            "Check the hostname and the network connection.",
        ) from None

    resolved: List[str] = []
    for info in infos or ():
        try:
            raw_ip = str(info[4][0])
        except (IndexError, TypeError):
            continue
        if "%" in raw_ip:  # IPv6 zone id, e.g. fe80::1%en0 — never public
            raw_ip = raw_ip.split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            raise PdfeError(
                "url_blocked",
                f"Refusing to use an unverifiable resolution result: {raw_ip!r}",
            ) from None
        if not _is_public_address(ip):
            raise PdfeError(
                "url_blocked",
                f"Refusing to connect to non-public address {ip} (host {host!r}).",
                "Only public internet addresses are allowed.",
            )
        resolved.append(str(ip))

    if not resolved:
        raise PdfeError("dns_error", f"DNS returned no usable address for {host!r}.")
    return resolved[0]


# ── URL parsing / validation ─────────────────────────────────────


@dataclass(frozen=True)
class _Target:
    """One validated hop: URL, hostname for Host/SNI, pinned IP and path."""

    url: str
    host: str
    ip: str
    path: str


def _request_target(parts: urllib.parse.SplitResult) -> str:
    """Build an ASCII request target (path + query) for ``http.client``."""
    path = parts.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    target = urllib.parse.quote(path, safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        target += "?" + urllib.parse.quote(parts.query, safe="=&%:@!$'()*+,;/-._~?")
    return target


def _split_https_url(raw_url) -> tuple:
    """Return ``(host, request_target)`` or raise ``PdfeError``.

    Rejects: non-https schemes, missing / malformed hostnames, userinfo
    (``user:pass@host``), whitespace / control characters, and explicit
    non-443 ports.
    """
    if not isinstance(raw_url, str):
        raise PdfeError("url_scheme", "URL must be a string.")
    text = raw_url.strip()
    if not text:
        raise PdfeError("url_scheme", "URL is empty.")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        # urlsplit tolerates most of these; a URL with embedded whitespace is
        # either a caller bug or a request-smuggling attempt.
        raise PdfeError("url_scheme", "URL must not contain whitespace or control characters.")
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise PdfeError("url_scheme", f"URL could not be parsed: {exc}") from None

    scheme = (parts.scheme or "").lower()
    if scheme != "https":
        raise PdfeError(
            "url_scheme",
            f"Only https:// URLs are allowed (got {scheme or 'no scheme'}).",
        )
    if parts.username is not None or parts.password is not None:
        raise PdfeError("url_scheme", "URL must not contain userinfo (user:pass@host).")

    try:
        host = parts.hostname
    except ValueError as exc:  # e.g. malformed IPv6 literal
        raise PdfeError("url_scheme", f"URL hostname is invalid: {exc}") from None
    if not host:
        raise PdfeError("url_scheme", "URL has no hostname.")

    try:
        port = parts.port
    except ValueError:
        raise PdfeError("url_scheme", "URL port is invalid.") from None
    if port is not None and port != ALLOWED_PORT:
        raise PdfeError(
            "url_blocked",
            f"Only port {ALLOWED_PORT} is allowed (got {port}).",
        )

    return host, _request_target(parts)


def _prepare_target(raw_url) -> _Target:
    """Validate one hop end to end: scheme/host/port, then every resolved IP."""
    host, path = _split_https_url(raw_url)
    ip = _resolve_public_ip(host)
    return _Target(url=str(raw_url).strip(), host=host, ip=ip, path=path)


# ── Pinned connection (DNS-rebinding defence) ────────────────────


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that dials a pre-validated IP instead of re-resolving.

    ``host`` is the URL hostname, so ``http.client`` still emits
    ``Host: <hostname>`` and TLS uses ``server_hostname=<hostname>`` for SNI and
    certificate verification.  Only the TCP destination is overridden.
    """

    def __init__(self, host: str, pinned_ip: str, context, timeout: float):
        super().__init__(host, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        sock = socket.create_connection(
            (self._pinned_ip, ALLOWED_PORT), timeout=CONNECT_TIMEOUT
        )
        try:
            wrapped = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise
        try:
            wrapped.settimeout(READ_TIMEOUT)
        except OSError:
            pass
        self.sock = wrapped


# ── HTTP layer ───────────────────────────────────────────────────


def _declared_length(response: http.client.HTTPResponse) -> Optional[int]:
    raw = response.getheader("Content-Length")
    if raw is None:
        return None
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _media_type(header_value: Optional[str]) -> str:
    if not header_value:
        return ""
    return header_value.split(";", 1)[0].strip().lower()


def _read_limited(response: http.client.HTTPResponse, max_bytes: int) -> bytes:
    """Stream the body, aborting as soon as it exceeds ``max_bytes``."""
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = response.read(READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise PdfeError(
                "url_too_large",
                f"Response body exceeds the {max_bytes // (1024 * 1024)} MiB limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _fetch_bytes(raw_url: str, max_bytes: int) -> tuple:
    """Fetch the PDF bytes, following redirects with per-hop re-validation.

    Returns ``(data, content_type, final_url)``.
    """
    # Validate the first hop before touching TLS at all: a rejected URL must
    # fail closed without creating a context or opening a socket.
    target = _prepare_target(raw_url)
    # One context for the whole chain; redirects to a different host still get
    # certificate + hostname verification because SNI is set per connection.
    context = ssl.create_default_context()
    redirects = 0

    while True:
        logger.debug("urlfetch: GET %s", _redacted_url(target.url))
        conn = _PinnedHTTPSConnection(target.host, target.ip, context, CONNECT_TIMEOUT)
        try:
            conn.request("GET", target.path, headers=_REQUEST_HEADERS)
            response = conn.getresponse()
            status = response.status

            if 300 <= status < 400:
                location = response.getheader("Location")
                response.close()
                if not location or not location.strip():
                    raise PdfeError(
                        "http_error", f"Redirect response (HTTP {status}) has no Location header."
                    )
                if redirects >= MAX_REDIRECTS:
                    raise PdfeError(
                        "http_error",
                        f"Too many redirects (more than {MAX_REDIRECTS}).",
                    )
                redirects += 1
                next_url = urllib.parse.urljoin(target.url, location.strip())
                # Every hop is a brand-new trust decision: scheme, host, port
                # and all of its addresses are validated again.
                target = _prepare_target(next_url)
                logger.debug("urlfetch: redirect %d -> https://%s", redirects, target.host)
                continue

            if status != 200:
                reason = response.reason
                response.close()
                raise PdfeError("http_error", f"Unexpected HTTP status {status} {reason}.")

            content_type = _media_type(response.getheader("Content-Type"))
            declared = _declared_length(response)
            if declared is not None and declared > max_bytes:
                response.close()
                raise PdfeError(
                    "url_too_large",
                    f"Content-Length {declared} exceeds the "
                    f"{max_bytes // (1024 * 1024)} MiB limit.",
                )
            data = _read_limited(response, max_bytes)
            return data, content_type, target.url
        finally:
            conn.close()


# ── PDF parsing ─────────────────────────────────────────────────


def _looks_like_pdf(data: bytes, content_type: str) -> bool:
    if content_type in _PDF_MEDIA_TYPES:
        return True
    return _PDF_MAGIC in data[:SNIFF_BYTES]


def _select_pages(spec, total: int) -> tuple:
    """Return ``(0-based page indices, truncated)`` for the pages argument."""
    if spec is None or (isinstance(spec, str) and not spec.strip()):
        spec = "1-3"
    if isinstance(spec, str) and spec.strip().lower() in _ALL_PAGES_SPECS:
        capped = min(total, MAX_ALL_PAGES)
        return list(range(capped)), total > MAX_ALL_PAGES
    try:
        pages = parse_page_ranges(spec, total=total, one_based=True)
    except ValueError as exc:
        raise PdfeError(
            "invalid_pages", f"Invalid pages value: {exc}", "Use e.g. '1-3' or 'all'."
        ) from None
    return pages, False


def _parse_pdf(data: bytes, pages_spec) -> tuple:
    """Open the PDF in memory and extract text.

    Returns ``(page_count, pages_text, title, truncated)``.
    """
    doc = None
    try:
        try:
            doc = fitz.open(stream=data, filetype="pdf")
        except Exception as exc:  # fitz.FileDataError / corrupted stream
            logger.debug("urlfetch: PDF open failed: %s", exc)
            raise PdfeError(
                "invalid_pdf", "The downloaded content is not a readable PDF."
            ) from None
        if getattr(doc, "needs_pass", 0):
            raise PdfeError(
                "encrypted_pdf",
                "The PDF is password protected and cannot be read.",
                "Decrypt the file first, or fetch a non-encrypted copy.",
            )
        total = doc.page_count
        selected, truncated = _select_pages(pages_spec, total)
        pages_text = [
            {"page": index + 1, "text": doc.load_page(index).get_text("text")}
            for index in selected
        ]
        metadata = doc.metadata or {}
        title = metadata.get("title") or None
        return total, pages_text, title, truncated
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:  # pragma: no cover - close() on fitz is reliable
                pass


# ── Disk output (explicit save_to only) ─────────────────────────


def _save_bytes(data: bytes, save_to) -> str:
    """Atomically write ``data`` to ``save_to``; returns the absolute path."""
    try:
        target = Path(str(save_to)).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise PdfeError("write_error", f"Invalid save_to path: {exc}") from None
    if target.is_dir():
        raise PdfeError("write_error", f"save_to points at a directory: {target}")

    parent = target.parent
    try:
        ensure_output_dir(parent)
    except OSError as exc:
        raise PdfeError(
            "write_error", f"Cannot create output directory {parent}: {exc}"
        ) from None

    tmp_path: Optional[Path] = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=".pdfeverything_url_", suffix=".pdf", dir=str(parent)
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        # Same-directory temp file: os.replace stays on one filesystem and the
        # target never exists half-written.
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        raise PdfeError("write_error", f"Could not save the PDF: {exc}") from None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    try:
        os.chmod(target, 0o644)
    except OSError:
        pass  # Windows / exotic filesystems: best effort
    return str(target)


# ── Public API ──────────────────────────────────────────────────


def _clamp_max_mb(value) -> int:
    """Clamp ``max_mb`` into [MIN_MAX_MB, MAX_MAX_MB]; bad values default."""
    try:
        mb = float(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_MB
    if mb != mb:  # NaN
        return DEFAULT_MAX_MB
    return max(MIN_MAX_MB, min(MAX_MAX_MB, int(mb)))


def _redacted_url(raw_url) -> str:
    """Scheme + host only — query strings may carry access tokens."""
    try:
        parts = urllib.parse.urlsplit(str(raw_url))
        host = parts.hostname or ""
        if ":" in host:  # IPv6 literal needs brackets to be readable
            host = f"[{host}]"
        return f"{parts.scheme}://{host}"
    except Exception:
        return "<url>"


def fetch_pdf(url: str, pages: str = "1-3", save_to: Optional[str] = None,
              max_mb: int = 50) -> dict:
    """Fetch a PDF over HTTPS, parse it in memory and optionally save it.

    Args:
        url: ``https://`` URL.  Plain ``http``, ``file``, ``ftp``, ``data``,
            userinfo URLs and non-443 ports are rejected.
        pages: page-range string understood by :func:`core.utils.parse_page_ranges`
            (``"1-3"``, ``"1,4,7"``, ``"all"``); ``all`` is capped to 20 pages.
        save_to: explicit output path.  ``None`` means memory only — this
            function never writes a cache by itself (``cache_written`` is
            always ``False``).
        max_mb: size limit in MiB, clamped to [1, 200].

    Returns the standard payload from :mod:`core.errors`::

        {"success": True, "url", "final_url", "bytes", "content_type",
         "pages", "title", "saved_to", "cache_written": False,
         "pages_text": [{"page": 1, "text": ...}], "content_warning"}

    Failure codes: ``url_scheme``, ``url_blocked``, ``dns_error``,
    ``url_too_large``, ``url_timeout``, ``http_error``, ``not_pdf``,
    ``invalid_pdf``, ``encrypted_pdf``, ``invalid_pages``, ``write_error``.
    """
    max_bytes = _clamp_max_mb(max_mb) * 1024 * 1024
    try:
        data, content_type, final_url = _fetch_bytes(url, max_bytes)
        if not _looks_like_pdf(data, content_type):
            raise PdfeError(
                "not_pdf",
                f"Response is not a PDF (Content-Type: {content_type or 'missing'}).",
            )
        total, pages_text, title, truncated = _parse_pdf(data, pages)

        saved_to = None
        if save_to:
            saved_to = _save_bytes(data, save_to)

        payload = ok(
            url=url,
            final_url=final_url,
            bytes=len(data),
            content_type=content_type,
            pages=total,
            title=title,
            saved_to=saved_to,
            cache_written=False,
            pages_text=pages_text,
            content_warning=CONTENT_WARNING,
        )
        if truncated:
            payload["pages_truncated"] = True
        return payload
    except PdfeError as exc:
        return exc.to_dict()
    except TimeoutError:
        return error(
            "url_timeout",
            f"Timed out while fetching {_redacted_url(url)}.",
            f"Connect / read timeout is {CONNECT_TIMEOUT:g}s each.",
        )
    except (ssl.SSLError, OSError, http.client.HTTPException) as exc:
        return error(
            "http_error",
            f"Network request to {_redacted_url(url)} failed: {exc}",
        )
    except Exception:
        logger.exception("urlfetch: unexpected error for %s", _redacted_url(url))
        return error("internal_error", "Unexpected error while fetching the URL.")
