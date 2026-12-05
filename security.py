"""
TikProfitPro: shared security helpers
=====================================
- normalize_plan()  one place that turns users.plan into free / pro / ultimate
- client_ip()       caller IP behind Cloudflare / Render (CF header only from Cloudflare ranges)
- safe_fetch()      outbound HTTP fetch that refuses private/internal addresses (SSRF guard)
- is_http_url()     http(s) URL check for stored links
- parse_uuid()      UUID path params
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import socket
import uuid
from typing import Optional
from urllib.parse import urljoin, urlsplit

import httpx

log = logging.getLogger("tikprofitpro.security")

PAID_PLANS = ("pro", "ultimate")


# ---------------------------------------------------------------------------
# plans
# ---------------------------------------------------------------------------
def normalize_plan(raw) -> str:
    """None / '' / 'Free' / 'cancelled' / anything unknown -> 'free'. 'Pro ' -> 'pro'."""
    p = str(raw or "").strip().lower()
    return p if p in PAID_PLANS else "free"


def is_paid(plan) -> bool:
    return normalize_plan(plan) in PAID_PLANS


# ---------------------------------------------------------------------------
# identity helpers
# ---------------------------------------------------------------------------
def normalize_email(raw) -> str:
    return str(raw or "").strip().lower()


def email_hash(email: Optional[str]) -> str:
    """Short, non-reversible tag for logs (never log the email itself)."""
    if not email:
        return "-"
    return hashlib.sha256(normalize_email(email).encode()).hexdigest()[:10]


def parse_uuid(value) -> Optional[str]:
    try:
        return str(uuid.UUID(str(value).strip()))
    except (ValueError, AttributeError, TypeError):
        return None


# Cloudflare's published edge ranges (https://www.cloudflare.com/ips-v4 and /ips-v6, fetched 2026-12-03).
# CF-Connecting-IP is only believed when the request really arrived from one of these. Override the whole
# list with TRUSTED_PROXY_CIDRS (comma-separated CIDRs) if Cloudflare publishes new ranges or another
# trusted proxy sits in front of the app.
CLOUDFLARE_CIDRS = (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32",
)

_trusted_cache: tuple[str, tuple] = ("\0", ())


def trusted_proxy_networks() -> tuple:
    """Parsed TRUSTED_PROXY_CIDRS (read at call time, cached per value), else the Cloudflare list."""
    global _trusted_cache
    raw = os.getenv("TRUSTED_PROXY_CIDRS") or ""
    if _trusted_cache[0] == raw:
        return _trusted_cache[1]
    cidrs = [c.strip() for c in raw.split(",") if c.strip()] or list(CLOUDFLARE_CIDRS)
    nets = []
    for c in cidrs:
        try:
            nets.append(ipaddress.ip_network(c, strict=False))
        except ValueError:
            log.warning("TRUSTED_PROXY_CIDRS: ignoring invalid entry %r", c)
    _trusted_cache = (raw, tuple(nets))
    return _trusted_cache[1]


def _parse_ip(value) -> Optional[ipaddress._BaseAddress]:
    try:
        ip = ipaddress.ip_address(str(value or "").strip().split("%")[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip


def _is_internal(ip) -> bool:
    return ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local)


def is_trusted_proxy(ip) -> bool:
    ip = ip if isinstance(ip, (ipaddress.IPv4Address, ipaddress.IPv6Address)) else _parse_ip(ip)
    return ip is not None and any(ip.version == n.version and ip in n for n in trusted_proxy_networks())


def peer_ip(request) -> str:
    """The address that opened the connection to our hosting edge.
    - request.client.host is the TCP peer. On Render that is Render's own internal proxy (a private
      address), which appends the real connecting address as the LAST X-Forwarded-For entry; earlier XFF
      entries are client-supplied and never used.
    - A public TCP peer (no internal proxy in between) is used as is."""
    host = request.client.host if request.client else ""
    ip = _parse_ip(host)
    if ip is None or _is_internal(ip):
        xff = request.headers.get("x-forwarded-for") or ""
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts and _parse_ip(parts[-1]) is not None:
            return str(_parse_ip(parts[-1]))
    return str(ip) if ip is not None else (host or "unknown")


def client_ip(request) -> str:
    """Caller IP for rate limits and logs. CF-Connecting-IP is trusted ONLY when the connection really came
    from a Cloudflare edge (peer_ip in CLOUDFLARE_CIDRS / TRUSTED_PROXY_CIDRS). Anyone calling the origin
    directly with a forged CF-Connecting-IP is keyed by their own address instead."""
    peer = peer_ip(request)
    if is_trusted_proxy(peer):
        cf = _parse_ip(request.headers.get("cf-connecting-ip"))
        if cf is not None:
            return str(cf)
    return peer


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------
def is_http_url(value) -> bool:
    """True only for absolute http(s) URLs with a host (drops javascript:, data:, relative...)."""
    if not value or not isinstance(value, str):
        return False
    v = value.strip()
    if any(c in v for c in ("\n", "\r", "\t", " ")):
        return False
    try:
        parts = urlsplit(v)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


class UnsafeURL(Exception):
    """The URL (or a redirect) points somewhere we refuse to fetch."""


def _ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified or not ip.is_global
    )


def _resolve_public(host: str, port: int) -> list[str]:
    """All addresses for host; raises UnsafeURL if ANY of them is non-public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise UnsafeURL(f"DNS lookup failed for {host}") from e
    addrs = sorted({i[4][0] for i in infos})
    if not addrs:
        raise UnsafeURL(f"no address for {host}")
    for a in addrs:
        if not _ip_is_public(ipaddress.ip_address(a.split("%")[0])):
            raise UnsafeURL(f"{host} resolves to a non-public address")
    return addrs


def check_url(url: str) -> None:
    """Raise UnsafeURL unless url is http(s) to a host that only resolves to public IPs."""
    if not is_http_url(url):
        raise UnsafeURL("only absolute http(s) URLs are allowed")
    parts = urlsplit(url)
    if parts.username or parts.password:
        raise UnsafeURL("credentials in URL are not allowed")
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:  # literal IP: check directly (also catches decimal/odd forms that getaddrinfo normalises)
        if not _ip_is_public(ipaddress.ip_address(host)):
            raise UnsafeURL("non-public address")
        return
    except ValueError:
        pass
    if host.lower() in ("localhost",) or host.lower().endswith((".localhost", ".internal", ".local")):
        raise UnsafeURL("internal host name")
    _resolve_public(host, port)


_UA = {"User-Agent": "Mozilla/5.0 (TikProfitPro fetch)"}


class FetchResult:
    """What safe_fetch returns: final url, headers, and the (capped, already decoded) body."""

    def __init__(self, url: str, status_code: int, headers, content: bytes):
        self.url = url
        self.status_code = status_code
        self.headers = headers
        self.content = content

    @property
    def text(self) -> str:
        ctype = self.headers.get("content-type", "")
        enc = "utf-8"
        if "charset=" in ctype:
            enc = ctype.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            return self.content.decode(enc, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")


def safe_fetch(url: str, max_bytes: int = 4_000_000, timeout: float = 15.0, max_redirects: int = 3,
               content_type_prefix: Optional[str] = None, headers: Optional[dict] = None) -> Optional[FetchResult]:
    """GET url with SSRF protection. Returns a FetchResult whose .content is at most max_bytes,
    or None when the fetch failed / was refused / was too large. Redirects are followed by hand
    (max_redirects) and every hop is re-checked.

    Note: the host is resolved and checked, then httpx resolves it again to connect. A DNS rebinding
    attacker with a very short TTL could in theory win that race; the timeout and byte cap bound the damage."""
    current = url
    hdrs = {**_UA, **(headers or {})}
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False, headers=hdrs) as client:
            for _ in range(max_redirects + 1):
                check_url(current)
                with client.stream("GET", current) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        loc = r.headers.get("location")
                        if not loc:
                            return None
                        current = urljoin(current, loc)
                        continue
                    if r.status_code != 200:
                        return None
                    ctype = r.headers.get("content-type", "")
                    if content_type_prefix and not ctype.startswith(content_type_prefix):
                        return None
                    clen = r.headers.get("content-length")
                    if clen and clen.isdigit() and int(clen) > max_bytes:
                        return None
                    buf = bytearray()
                    for chunk in r.iter_bytes():
                        buf += chunk
                        if len(buf) > max_bytes:
                            return None
                    return FetchResult(current, 200, r.headers, bytes(buf))
            return None  # too many redirects
    except UnsafeURL as e:
        log.warning("safe_fetch refused: %s", e)
        return None
    except httpx.HTTPError as e:
        log.info("safe_fetch failed: %s", type(e).__name__)
        return None
