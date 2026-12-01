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
resolver may not speak mDNS). The check runs at startup (logged) and again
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
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

import httpx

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


@dataclass(frozen=True)
class EndpointDecision:
    host: str
    tier: EndpointTier


def system_resolve(host: str) -> list[str]:
    """All addresses the system resolver returns for `host` (may raise OSError)."""

    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def _tier_of_ip(addr: str) -> EndpointTier:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])  # drop IPv6 zone id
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
    """Tier of a host name or IP literal (see module docstring)."""

    host = normalize_host(host)
    if not host:
        return "public"
    try:
        return _tier_of_ip(host)
    except ValueError:
        pass  # not an IP literal
    if host == "localhost" or host.endswith(".localhost"):
        return "loopback"  # RFC 6761: always the local machine
    is_mdns = host.endswith(".local")
    try:
        addrs = resolve(host)
    except OSError:
        addrs = []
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

    parsed = httpx.URL(url)
    host = normalize_host(parsed.host)
    if parsed.scheme not in ("http", "https") or not host:
        raise LLMEndpointBlocked(host=host or url, tier="public", reason="not an http(s) URL")

    tier = classify_host(host, resolve=resolve)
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
    "Resolver",
    "check_llm_endpoint",
    "classify_host",
    "normalize_host",
    "system_resolve",
]
