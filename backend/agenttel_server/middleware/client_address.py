"""The address a request came from, believing X-Forwarded-For only from a trusted proxy.

Behind the bundled nginx every request connects from the frontend container. nginx sends
``$proxy_add_x_forwarded_for``: what the client sent, then the address nginx saw. Only the entries a
trusted proxy wrote can be believed; everything to their left can be made up by the client.

    peer not a trusted proxy (TRUSTED_PROXIES) ─▶ the peer, whatever the header says
    peer trusted, header "a, b, c" ─────────────▶ walk from the right: c, then b, then a,
                                                  skipping trusted proxies; the first entry
                                                  that isn't one is the client
    an entry that isn't an address ─────────────▶ the walk ends: the last address reached
    every entry a trusted proxy ────────────────▶ the leftmost of them
    no peer, or a peer that isn't an address ───▶ its name, or "unknown", as before

An IPv4-mapped address (``::ffff:1.2.3.4``) reads as the IPv4 one, and an IPv6 client is counted by
its /64, as one host owns that many.

TRUSTED_PROXIES holds host names, addresses and CIDRs. A name is trusted at every address it
resolves to. It's looked up off the event loop, only for a request with the header, waited on for
1 second at most, and its answer kept 10 seconds, a failed one too: a name that doesn't resolve is
trusted at no address. "*", a /0 and an entry that can't be read are ignored, with one warning when
the setting is first read. The request limit for callers without a login (rate_limit_tenant.py), the
failed sign-in limit and the sign-up limit (api/auth.py), and ingest's limit on failed key lookups
(ingest_auth.py) use this.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import time
from dataclasses import dataclass
from functools import lru_cache

from starlette.requests import Request

from agenttel_server.config import settings

logger = logging.getLogger(__name__)

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Network = ipaddress.IPv4Network | ipaddress.IPv6Network

LOOKUP_WAIT_SECONDS = 1.0
LOOKUP_KEPT_SECONDS = 10.0
IPV6_CLIENT_PREFIX = 64

_HOST_NAME = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
_clock = time.monotonic


@dataclass(frozen=True)
class TrustedProxies:
    networks: tuple[Network, ...] = ()
    names: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.networks or self.names)


@lru_cache(maxsize=8)
def trusted_proxies(setting: str) -> TrustedProxies:
    """TRUSTED_PROXIES read once per value; what can't be trusted is left out, with one warning."""
    networks: list[Network] = []
    names: list[str] = []
    ignored: list[str] = []
    for entry in (part.strip() for part in setting.split(",")):
        if not entry:
            continue
        network = _network(entry)
        if network is not None:
            if network.prefixlen == 0:
                ignored.append(entry)
            else:
                networks.append(network)
        elif _HOST_NAME.match(entry) and not entry.replace(".", "").isdigit() and "/" not in entry:
            names.append(entry.lower())
        else:
            ignored.append(entry)
    if ignored:
        logger.warning(
            "TRUSTED_PROXIES: ignoring %s (not a host name, address or CIDR, or one that trusts everyone)",
            ", ".join(repr(entry) for entry in ignored),
        )
    return TrustedProxies(tuple(networks), tuple(names))


def _network(entry: str) -> Network | None:
    try:
        network = ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return None
    if isinstance(network, ipaddress.IPv6Network) and network.network_address.ipv4_mapped is not None:
        mapped = network.network_address.ipv4_mapped
        return ipaddress.ip_network(f"{mapped}/{max(network.prefixlen - 96, 0)}", strict=False)
    return network


def _address(text: str) -> Address | None:
    """An entry or a peer as an address: ``::ffff:1.2.3.4`` as 1.2.3.4. None if it isn't one."""
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _counted_as(address: Address) -> str:
    """How a client is counted: an IPv4 address alone, an IPv6 one by its /64."""
    if isinstance(address, ipaddress.IPv6Address):
        return str(ipaddress.ip_network(f"{address}/{IPV6_CLIENT_PREFIX}", strict=False))
    return str(address)


# --- names ------------------------------------------------------------------------------------


@dataclass
class _Lookup:
    """A name's addresses: the last answer and until when it's kept, and the lookup in flight."""

    answer: frozenset[Address] = frozenset()
    kept_until: float = 0.0
    running: asyncio.Future | None = None
    loop: asyncio.AbstractEventLoop | None = None


_lookups: dict[str, _Lookup] = {}


async def _getaddrinfo(name: str) -> list:
    """The system resolver, in the event loop's thread pool."""
    return await asyncio.get_running_loop().getaddrinfo(name, None, type=socket.SOCK_STREAM)


async def _resolve(name: str) -> frozenset[Address]:
    found: set[Address] = set()
    for *_, sockaddr in await _getaddrinfo(name):
        address = _address(str(sockaddr[0]).split("%", 1)[0])
        if address is not None:
            found.add(address)
    return frozenset(found)


async def _addresses(name: str) -> frozenset[Address]:
    """The addresses a trusted name resolves to now: kept 10 s, waited on 1 s, none on failure."""
    loop = asyncio.get_running_loop()
    lookup = _lookups.get(name)
    if lookup is None or lookup.loop is not loop:  # a test's loop that has gone keeps nothing
        lookup = _lookups[name] = _Lookup(loop=loop)
    if _clock() < lookup.kept_until:
        return lookup.answer
    if lookup.running is None:  # one lookup at a time: a hung one isn't started again
        running = lookup.running = asyncio.ensure_future(_resolve(name))

        def done(task: asyncio.Future, lookup: _Lookup = lookup) -> None:
            lookup.running = None
            lookup.kept_until = _clock() + LOOKUP_KEPT_SECONDS
            if task.cancelled() or task.exception() is not None:
                error = "cancelled" if task.cancelled() else task.exception()
                logger.warning("TRUSTED_PROXIES: %r didn't resolve (%s): not trusted for %.0f s", name, error, LOOKUP_KEPT_SECONDS)
                lookup.answer = frozenset()
            else:
                lookup.answer = task.result()

        running.add_done_callback(done)
    try:
        return await asyncio.wait_for(asyncio.shield(lookup.running), LOOKUP_WAIT_SECONDS)
    except Exception:  # noqa: BLE001 - not resolved in time, or not at all: trusted at no address
        if lookup.running is not None:  # still waiting: don't wait again for 10 s
            lookup.answer, lookup.kept_until = frozenset(), _clock() + LOOKUP_KEPT_SECONDS
            logger.warning("TRUSTED_PROXIES: %r didn't resolve within %.0f s: not trusted for now", name, LOOKUP_WAIT_SECONDS)
        return frozenset()


async def _trusted_addresses(trusted: TrustedProxies) -> frozenset[Address]:
    if not trusted.names:
        return frozenset()
    answers = await asyncio.gather(*(_addresses(name) for name in trusted.names))
    return frozenset().union(*answers)


# --- the address ------------------------------------------------------------------------------


async def client_address(request: Request) -> str:
    """The address to count a request under, by the rules in the module docstring."""
    peer = request.client.host if request.client else None
    if not peer:
        return "unknown"
    peer_address = _address(peer)
    if peer_address is None:
        return peer
    lines = request.headers.getlist("x-forwarded-for")
    trusted = trusted_proxies(settings.trusted_proxies)
    if not lines or not trusted:
        return _counted_as(peer_address)
    by_name = await _trusted_addresses(trusted)

    def is_trusted(address: Address) -> bool:
        return address in by_name or any(address in network for network in trusted.networks)

    if not is_trusted(peer_address):
        return _counted_as(peer_address)
    reached = peer_address
    entries = ",".join(lines).split(",")  # repeated header lines, in order, as one list
    for entry in reversed(entries):
        address = _address(entry)
        if address is None:
            break
        if not is_trusted(address):
            return _counted_as(address)
        reached = address
    return _counted_as(reached)
