"""Guard on where LLM requests may go (v0.3).

A personal AI sends its owner's prompts and memory to the LLM. Sending them
to a machine outside the home without the owner knowing defeats the point
of running Onda at home, so every LLM endpoint is classified in one of
three tiers:

    loopback  127.0.0.0/8, ::1, `localhost`        -> always allowed
    lan       RFC 1918, fc00::/7, link-local,       -> allowed after a per-host
              `*.local` names                          confirmation
    public    everything else                       -> allowed only with
                                                       ONDA_ALLOW_REMOTE_LLM=true
                                                       AND a confirmation

A hostname is resolved and classified by the *least* local of its addresses
(one public address makes the whole name public). An unresolvable name is
treated as public, except `*.local`, which is LAN by definition (the system
resolver may not speak mDNS). A malformed host (empty or over-long labels,
invalid IDNA, characters no host name has, anything the resolver rejects
with something other than "not found") has no tier: it is refused, and no
confirmation can allow it. The check runs at startup (logged) and again
before every request.

A confirmation records the tier the user saw the warning for. A host
confirmed as LAN that later resolves to a public address needs a new
confirmation for the public tier (the warning is different).

Known limit, accepted for v0.3: the check resolves the name, then httpx
resolves it again to connect. A DNS answer that changes in between
(rebinding) is not caught. IP literals or `localhost` avoid the problem;
docs/v0.3-m2.md discusses the alternatives.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

import httpx
import idna

EndpointTier = Literal["loopback", "lan", "public"]
_ORDER: dict[str, int] = {"loopback": 0, "lan": 1, "public": 2}

# Explicit ranges rather than `ipaddress.is_private`, which also covers
# documentation, benchmarking and other special-purpose blocks.
_LAN_NETWORKS = [
    ipaddress.ip_network(n)
    for n in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",  # IPv4 link-local
        "fc00::/7",  # IPv6 unique local
        "fe80::/10",  # IPv6 link-local
    )
]

Resolver = Callable[[str], list[str]]
ConfirmationsProvider = Callable[[], Mapping[str, str]]


class LLMEndpointBlocked(Exception):
    """The configured LLM endpoint is not allowed for its tier."""

    def __init__(self, *, host: str, tier: EndpointTier, reason: str) -> None:
        super().__init__(f"LLM endpoint {host!r} ({tier}) blocked: {reason}")
        self.host = host
        self.tier = tier
        self.reason = reason


class LLMHostMalformed(LLMEndpointBlocked):
    """The URL or its host is not valid: refused, no confirmation can allow it.

    The tier is "public" (the strictest) only because callers log one.
    """

    def __init__(self, *, host: str) -> None:
        super().__init__(host=host, tier="public", reason="malformed URL or host name")


@dataclass(frozen=True)
class EndpointDecision:
    host: str
    tier: EndpointTier


def system_resolve(host: str) -> list[str]:
    """All addresses the system resolver returns for `host` (may raise OSError)."""

    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


# Resolver errors that say nothing against the name itself: it does not exist,
# has no address, or no DNS server answered (box offline). Any other error
# means the resolver rejected the name. EAI_NODATA is missing on some systems.
_NOT_FOUND = {
    getattr(socket, name)
    for name in ("EAI_NONAME", "EAI_NODATA", "EAI_AGAIN")
    if hasattr(socket, name)
}

# One ASCII label. Underscores are not valid in host names but are common on
# LANs (Docker Compose, Windows machines) and resolvers accept them.
_LABEL_RE = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")


def _ascii_host(host: str) -> str:
    """The ASCII form of a host name, or LLMHostMalformed.

    Uses the `idna` package on the whole name, as httpx does to connect, so
    the name classified is the name contacted. Python's own codec, used by
    `socket.getaddrinfo`, follows the older IDNA 2003, which maps some names
    to a different one (`straße` -> `strasse`).
    """

    try:
        name = host if host.isascii() else idna.encode(host).decode("ascii")
        labels = name.split(".")
        if len(name) > 253 or not all(_LABEL_RE.fullmatch(label) for label in labels):
            raise LLMHostMalformed(host=host)
        for label in labels:
            if label.startswith("xn--"):
                idna.decode(label)  # raises on invalid punycode
    except UnicodeError:  # idna.IDNAError is a UnicodeError
        raise LLMHostMalformed(host=host) from None
    return name


def _tier_of_ip(addr: str) -> EndpointTier:
    # Drop the IPv6 zone id. IPv4 has none: "127.0.0.1%x" is not an address.
    ip = ipaddress.ip_address(addr.split("%", 1)[0] if ":" in addr else addr)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return "loopback"
    if any(ip in net for net in _LAN_NETWORKS):
        return "lan"
    return "public"


def _least_local(tiers: list[EndpointTier]) -> EndpointTier:
    return max(tiers, key=lambda t: _ORDER[t])


def normalize_host(host: str) -> str:
    return host.strip().strip("[]").rstrip(".").lower()


def classify_host(host: str, *, resolve: Resolver = system_resolve) -> EndpointTier:
    """Tier of a host name or IP literal (see module docstring).

    Raises LLMHostMalformed when the host is not valid.
    """

    if host.strip().endswith(".."):  # normalize_host would hide the empty label
        raise LLMHostMalformed(host=host)
    host = normalize_host(host)
    if not host:
        return "public"
    try:
        return _tier_of_ip(host)
    except ValueError:
        pass  # not an IP literal
    # Before the `localhost` and `.local` rules: "a..localhost" is not local.
    host = _ascii_host(host)
    if host == "localhost" or host.endswith(".localhost"):
        return "loopback"  # RFC 6761: always the local machine
    is_mdns = host.endswith(".local")
    try:
        addrs = resolve(host)
    except OSError as exc:
        if isinstance(exc, socket.gaierror) and exc.errno not in _NOT_FOUND:
            raise LLMHostMalformed(host=host) from exc
        addrs = []
    except ValueError as exc:  # UnicodeError included: the name was not even looked up
        raise LLMHostMalformed(host=host) from exc
    if not addrs:
        return "lan" if is_mdns else "public"
    tier = _least_local([_tier_of_ip(a) for a in addrs])
    if is_mdns:
        tier = _least_local([tier, "lan"])
    return tier


def check_llm_endpoint(
    url: str,
    *,
    allow_remote: bool,
    confirmations: Mapping[str, str],
    resolve: Resolver = system_resolve,
) -> EndpointDecision:
    """Return the decision for `url`, or raise LLMEndpointBlocked.

    `confirmations` maps a normalized host to the tier ("lan" or "public")
    the user confirmed it for.
    """

    try:
        parsed = httpx.URL(url)
        raw_host = parsed.host  # decodes punycode, so it can fail too
    except (httpx.InvalidURL, UnicodeError):
        # The URL is not echoed: it may carry credentials and this gets logged.
        raise LLMHostMalformed(host="<malformed>") from None
    host = normalize_host(raw_host)
    if parsed.scheme not in ("http", "https") or not host:
        raise LLMEndpointBlocked(host=host or url, tier="public", reason="not an http(s) URL")

    tier = classify_host(raw_host, resolve=resolve)
    if tier == "loopback":
        return EndpointDecision(host=host, tier=tier)

    # A confirmation only counts for its own tier or a less local one: "loopback"
    # is never stored, so the lowest meaningful value is "lan".
    confirmed_ok = _ORDER.get(confirmations.get(host, ""), -1) >= _ORDER[tier]
    if tier == "lan":
        if not confirmed_ok:
            raise LLMEndpointBlocked(
                host=host, tier=tier, reason="LAN endpoint needs a confirmation for this host"
            )
        return EndpointDecision(host=host, tier=tier)

    if not allow_remote:
        raise LLMEndpointBlocked(
            host=host,
            tier=tier,
            reason="public endpoint needs ONDA_ALLOW_REMOTE_LLM=true and a confirmation",
        )
    if not confirmed_ok:
        raise LLMEndpointBlocked(
            host=host, tier=tier, reason="public endpoint needs a confirmation for this host"
        )
    return EndpointDecision(host=host, tier=tier)


__all__ = [
    "ConfirmationsProvider",
    "EndpointDecision",
    "EndpointTier",
    "LLMEndpointBlocked",
    "LLMHostMalformed",
    "Resolver",
    "check_llm_endpoint",
    "classify_host",
    "normalize_host",
    "system_resolve",
]
