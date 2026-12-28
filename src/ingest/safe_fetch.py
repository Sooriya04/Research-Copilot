"""
src/ingest/safe_fetch.py
File use: SSRF-safe streaming PDF downloader with redirect re-validation, per-host concurrency limiting, size caps, and magic-byte verification.
- IngestError: Typed error carrying code, safe message, and retryable flag.
- validate_url_and_resolve_ips: Enforces http/https and rejects loopback, private, link-local, multicast, reserved, unspecified, and metadata IPs.
- safe_fetch_pdf: Streams a PDF under 45s/5s timeouts, max 5 redirects (each re-checked), max 40 MB, per-host semaphore(2), and %PDF header check.
"""

import asyncio
import ipaddress
import socket
from typing import Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx

from src.core.config import settings

PER_HOST_CONCURRENCY = 2
_HOST_SEMS: Dict[str, asyncio.Semaphore] = {}

IpResolver = Callable[[str], Awaitable[List[str]]]

_RETRYABLE_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}
_PAYWALLED_HTTP_CODES = {401, 402, 403}


class IngestError(Exception):
    """Typed ingestion error carrying machine code, safe user message, and retryability."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = (message or code)[:300]
        self.retryable = retryable


def _get_host_sem(host: str) -> asyncio.Semaphore:
    key = host.lower().strip()
    sem = _HOST_SEMS.get(key)
    if sem is None:
        sem = asyncio.Semaphore(PER_HOST_CONCURRENCY)
        _HOST_SEMS[key] = sem
    return sem


_NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    # Unwrap RFC 6052 NAT64/DNS64 well-known prefix (64:ff9b::/96) so public IPv4
    # destinations work on NAT64 networks while still blocking private/metadata IPs.
    if isinstance(addr, ipaddress.IPv6Address) and addr in _NAT64_PREFIX:
        addr = ipaddress.IPv4Address(addr.packed[-4:])
    if addr.is_loopback or addr.is_private or addr.is_link_local or addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        return True
    # Explicitly guard cloud metadata IPv4 (covered by link-local, kept explicit for clarity)
    if str(addr) == "169.254.169.254":
        return True
    return False


async def _default_resolve_ips(host: str) -> List[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise IngestError("download_failed", f"DNS resolution failed for '{host}'.", retryable=True) from exc
    ips: List[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str):
            ips.append(sockaddr[0])
    return ips


async def validate_url_and_resolve_ips(url: str, resolver: Optional[IpResolver] = None) -> str:
    """Validate URL scheme and reject hosts resolving to private/loopback/link-local/metadata IPs."""
    raw = (url or "").strip()
    if not raw:
        raise IngestError("download_failed", "Empty PDF URL.", retryable=False)

    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise IngestError("download_failed", f"Unsupported URL scheme '{parsed.scheme}'.", retryable=False)

    host = (parsed.hostname or "").strip()
    if not host:
        raise IngestError("download_failed", "PDF URL is missing a hostname.", retryable=False)

    # Literal IP check first
    try:
        ipaddress.ip_address(host)
        if _is_forbidden_ip(host):
            raise IngestError("download_failed", f"Blocked non-public IP address '{host}'.", retryable=False)
        return host
    except ValueError:
        pass

    resolve_fn = resolver or _default_resolve_ips
    ips = await resolve_fn(host)
    if not ips:
        raise IngestError("download_failed", f"Could not resolve hostname '{host}'.", retryable=True)
    for ip_str in ips:
        if _is_forbidden_ip(ip_str):
            raise IngestError(
                "download_failed",
                f"Blocked redirect or host '{host}' resolving to non-public IP.",
                retryable=False,
            )
    return host


def _polite_user_agent() -> str:
    email = getattr(settings, "openalex_email", None) or "researcher@example.com"
    ver = getattr(settings, "app_version", "0.1.0")
    return f"ResearchCopilot/{ver} (mailto:{email})"


async def safe_fetch_pdf(
    url: str,
    *,
    max_bytes: Optional[int] = None,
    timeout_s: Optional[float] = None,
    connect_timeout_s: float = 5.0,
    max_redirects: int = 5,
    client: Optional[httpx.AsyncClient] = None,
    resolver: Optional[IpResolver] = None,
) -> Tuple[bytes, str]:
    """Safely download a PDF with SSRF guards, redirect re-checks, streaming size cap, and %PDF magic check."""
    byte_limit = max_bytes if max_bytes is not None else int(getattr(settings, "ingest_max_pdf_mb", 40)) * 1024 * 1024
    total_timeout = float(timeout_s if timeout_s is not None else getattr(settings, "ingest_fetch_timeout_s", 45))
    timeout = httpx.Timeout(timeout=total_timeout, connect=connect_timeout_s, read=total_timeout)
    headers = {"User-Agent": _polite_user_agent(), "Accept": "application/pdf,*/*;q=0.5"}

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)

    current_url = url
    try:
        for hop in range(max_redirects + 1):
            host = await validate_url_and_resolve_ips(current_url, resolver=resolver)
            sem = _get_host_sem(host)
            async with sem:
                try:
                    async with http_client.stream(
                        "GET",
                        current_url,
                        headers=headers,
                        follow_redirects=False,
                        timeout=timeout,
                    ) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("location")
                            if not loc:
                                raise IngestError("download_failed", "Redirect response missing Location header.", retryable=False)
                            if hop >= max_redirects:
                                raise IngestError("download_failed", "Too many redirects while fetching PDF.", retryable=False)
                            current_url = urljoin(current_url, loc)
                            continue

                        if resp.status_code in _PAYWALLED_HTTP_CODES:
                            raise IngestError("paywalled", f"PDF access denied (HTTP {resp.status_code}).", retryable=False)

                        if resp.status_code in _RETRYABLE_HTTP_CODES:
                            raise IngestError(
                                "download_failed",
                                f"PDF server returned transient HTTP {resp.status_code}.",
                                retryable=True,
                            )

                        if resp.status_code != 200:
                            raise IngestError(
                                "download_failed",
                                f"PDF download failed with HTTP {resp.status_code}.",
                                retryable=False,
                            )

                        content_len = resp.headers.get("content-length")
                        if content_len:
                            try:
                                if int(content_len) > byte_limit:
                                    raise IngestError(
                                        "too_large",
                                        f"PDF exceeds maximum allowed size ({byte_limit // (1024 * 1024)} MB).",
                                        retryable=False,
                                    )
                            except ValueError:
                                pass

                        chunks: List[bytes] = []
                        total_read = 0
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            if not chunk:
                                continue
                            total_read += len(chunk)
                            if total_read > byte_limit:
                                raise IngestError(
                                    "too_large",
                                    f"PDF exceeds maximum allowed size ({byte_limit // (1024 * 1024)} MB).",
                                    retryable=False,
                                )
                            chunks.append(chunk)

                        data = b"".join(chunks)
                        if b"%PDF" not in data[:1024]:
                            raise IngestError(
                                "not_a_pdf",
                                "Downloaded file is not a valid PDF (missing %PDF header).",
                                retryable=False,
                            )
                        return data, current_url
                except IngestError:
                    raise
                except httpx.TimeoutException as exc:
                    raise IngestError("download_failed", f"PDF download timed out after {total_timeout:.0f}s.", retryable=True) from exc
                except httpx.HTTPError as exc:
                    raise IngestError("download_failed", f"Network error downloading PDF: {str(exc)[:160]}", retryable=True) from exc

        raise IngestError("download_failed", "Too many redirects while fetching PDF.", retryable=False)
    finally:
        if owns_client:
            await http_client.aclose()
