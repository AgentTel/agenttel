"""Where a notification channel may send: never a private or internal address, unless the install says so.

    saved config ──▶ check_destinations: literal addresses and local names ──▶ 422 destination_not_allowed
    a send or Test ─▶ check_url / check_host: a name is looked up too; nothing is sent when it is refused
    the connection ─▶ PinnedTransport / PinnedSMTP (email.py): looks the name up, checks every
                      address and connects to a checked one, with Host and SNI kept

The check at connect time is the one that counts: a name can answer with a public
address when it is saved and a private one a minute later (DNS rebinding), so the
connection never asks DNS again after the check. Redirects aren't followed.

What a channel's server sends back is held down too, since a tenant names that server: a POST has
an overall limit (``_ANSWER_LIMIT_SECONDS``), and all that counts of the answer is its status: a little
of the body is read and thrown away, and no more (``_StatusOnlyTransport``).

Refused: loopback, private (RFC 1918, fc00::/7), link-local (the instance metadata
address, 169.254.169.254, too), unspecified, multicast, reserved, CGNAT and everything else that isn't
globally routable, the same inside IPv6 (``::ffff:10.0.0.1``, 6to4), any way of
writing them (``2130706433``, ``0x7f.1``, ``0177.0.0.1``, ``127.0.0.1.``), local names
(``localhost``, ``*.localhost``, ...), and a name that resolves to any of them.

A save never asks DNS, and a Test says the same for a name refused and a name that
doesn't resolve (``UNDELIVERABLE_MESSAGE``). A send retries both alike, so it takes as
long for either. Otherwise anyone who can save a channel could use the answers, or the
time they take, to list the names on the install's internal DNS.

Every lookup, email's too, has the same limit (``_LOOKUP_TIMEOUT_SECONDS``) and runs on a
small pool of its own, so names that hang can't use up the threads the rest of the app
runs on. While they hang, other channels' lookups wait in that pool and can run out of
time, and the answer is then the one for a name that doesn't resolve.

What this can't hide: the resolver's own cost. An unknown name usually takes longer to
look up than a known one, and that difference can still be timed, by whoever can save a
channel and press Test. This is accepted. Evening it out would mean every send waiting
out the full limit.

The install's own ``SMTP_HOST`` isn't checked (``install_mail_addresses``): the operator
set it, and no tenant can change it. The connection to it stays pinned. Only the
install's own tenant sends through it (``dispatchers/email.py``), and another tenant can't
reach it by naming it, under any name or address (``names_install_mail``, ``reaches_install_mail``).
A relay whose name answers one address per lookup is known only by the answer it gives
now: naming another of its addresses can pass while that one isn't being answered.

``NOTIFY_ALLOWED_PRIVATE_DESTINATIONS`` lets one install post to its own services: a
comma-separated list of host names (matched whole, ignoring case; whatever they
resolve to is allowed) and addresses or CIDRs, in any way of writing them. An entry
that can't be used is a warning at startup (``warn_about_unusable_allowlist``).

An external MCP server goes through the same check and the same pinned connection, with a
list of its own, ``MCP_ALLOWED_PRIVATE_DESTINATIONS``: a channel only posts, but a server's
answer comes back to the tenant, so an entry for a channel mustn't open it to that too.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import ipaddress
import logging
import re
import socket
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from time import monotonic
from typing import Any

import httpx

from agenttel_server.config import settings
from agenttel_server.platform.channel_secrets import (
    ANOTHER_DOMAIN_MESSAGE,
    DESTINATION_KEYS,
    DISPATCHER_DESTINATIONS,
    ChannelConfigError,
    dns_name,
    names_another_host,
    readable_config,
    trimmed,
)
from agenttel_server.platform.context import is_install_tenant

logger = logging.getLogger(__name__)

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

# What a Test answers for a destination it wouldn't send to: an address or local name,
# which the person typed, so the answer tells them nothing new.
NOT_ALLOWED_MESSAGE = "This destination isn't allowed"
# For a name refused for what it resolves to, or one that doesn't resolve: the same words.
UNDELIVERABLE_MESSAGE = "Couldn't deliver to this destination"

_LOOKUP_TIMEOUT_SECONDS = 5.0
_LOOKUP_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="channel-dns")
_MIN_CONNECT_SECONDS = 0.1  # however little is left, a connection gets a try
_URL_KEYS = frozenset({"url", "webhook_url", "endpoint"})
_HOST_KEYS = frozenset({"host", "smtp_host"})
# One part of an IPv4 address written as a number: decimal, octal (0177) or hex (0x7f).
_NUMBER_PART = re.compile(r"0[xX][0-9a-fA-F]*|[0-9]+")
_ALLOWLIST_HOST = re.compile(r"[a-z0-9._-]+")
_HOST_TEXT = _ALLOWLIST_HOST  # what a DNS name or an IPv4 address is written with, once it is plain
_IPV4_IN_IPV6 = ipaddress.ip_network("::ffff:0:0/96")
# Longer than any address, with room for leading zeros. Python won't read a decimal over 4300 digits.
_MAX_NUMBER_PART_LENGTH = 40
# Names that are this machine wherever they are looked up, so a save can refuse them without asking DNS.
# The settings that list an install's exceptions. Each caller names its own.
NOTIFY_ALLOWLIST = "NOTIFY_ALLOWED_PRIVATE_DESTINATIONS"
MCP_ALLOWLIST = "MCP_ALLOWED_PRIVATE_DESTINATIONS"
# Top-level domains used for inside networks. A name under one says how the install is laid out.
_INSIDE_TLDS = frozenset({"internal", "intranet", "private", "local", "localdomain", "lan", "home", "corp"})
_LOCAL_NAMES = {
    "localhost": "127.0.0.1",
    "localhost.localdomain": "127.0.0.1",
    "ip6-localhost": "::1",
    "ip6-loopback": "::1",
}


class DestinationRefusedError(Exception):
    """This install doesn't send there. Carries no address: it goes no further than the log and a plain sentence.

    ``after_lookup``: refused for what a name resolved to, so the answer mustn't tell it
    apart from a name that doesn't resolve.
    """

    def __init__(self, *, after_lookup: bool = False) -> None:
        super().__init__()
        self.after_lookup = after_lookup


class LookupTimedOutError(OSError):
    """DNS didn't answer within the limit. To anyone who asks, the same as a name that doesn't resolve; to a caller with many to send, a reason to stop."""


class DestinationNotAllowedError(ChannelConfigError):
    """A channel config whose destination is a private or internal address."""

    code = "destination_not_allowed"

    def __init__(self, field: str, allowlist: str = NOTIFY_ALLOWLIST) -> None:
        how_to_allow = f" unless this install lists them in {allowlist}" if allowlist != NOTIFY_ALLOWLIST or is_install_tenant() else ""
        super().__init__(field, f"{field}: this destination isn't allowed. AgentTel doesn't send to private or internal addresses{how_to_allow}")


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------


def _ipv4_from_numbers(parts: list[str]) -> ipaddress.IPv4Address:
    """``127.1``, ``0x7f.0.0.1``, ``2130706433``: IPv4 as C's inet_aton reads it. Anything else number-shaped is refused."""
    if len(parts) > 4 or any(
        len(part) > _MAX_NUMBER_PART_LENGTH or _NUMBER_PART.fullmatch(part) is None for part in parts
    ):
        raise DestinationRefusedError
    numbers: list[int] = []
    for part in parts:
        try:
            if part[:2].lower() == "0x":
                numbers.append(int(part[2:] or "0", 16))
            elif len(part) > 1 and part.startswith("0"):
                numbers.append(int(part, 8))
            else:
                numbers.append(int(part))
        except ValueError as exc:
            raise DestinationRefusedError from exc
    last_bytes = 5 - len(numbers)  # the last number fills every byte left
    if any(number > 255 for number in numbers[:-1]) or numbers[-1] >= 256**last_bytes:
        raise DestinationRefusedError
    value = numbers[-1]
    for position, number in enumerate(numbers[:-1]):
        value += number << (8 * (3 - position))
    return ipaddress.IPv4Address(value)


def _literal_address(name: str) -> IpAddress | None:
    """The address ``name`` is written as, or None when it is a name.

    A host whose last label is a number can't be a DNS name: it is IPv4 written
    some way (``_ipv4_from_numbers``), or refused.
    """
    with contextlib.suppress(ValueError):
        return ipaddress.ip_address(name)
    parts = name.split(".")
    if _NUMBER_PART.fullmatch(parts[-1]) is None:
        return None
    return _ipv4_from_numbers(parts)


def _is_internal(address: IpAddress) -> bool:
    """Not somewhere on the public internet, IPv4 inside IPv6 read as the IPv4 it is."""
    if isinstance(address, ipaddress.IPv6Address):
        inner = address.ipv4_mapped or address.sixtofour
        if inner is not None:
            return _is_internal(inner)
        if address.is_site_local:
            return True
    return (
        not address.is_global
        or address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
        or address.is_reserved
    )


def _plain_host(host: str) -> str:
    """A host as it compares: lower case, no brackets or trailing dots, non-ASCII as DNS would read it."""
    name = host.strip().lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    name = name.rstrip(".")
    if not name:
        raise DestinationRefusedError
    if not name.isascii():
        try:
            name = dns_name(name).rstrip(".")  # the digits in ①②⑦.⓪.⓪.① are digits to DNS
        except UnicodeError as exc:
            raise DestinationRefusedError from exc
    return name


# ---------------------------------------------------------------------------
# NOTIFY_ALLOWED_PRIVATE_DESTINATIONS, MCP_ALLOWED_PRIVATE_DESTINATIONS
# ---------------------------------------------------------------------------


def _allowlist_network(text: str) -> IpNetwork | None:
    """The network an allowlist entry means, or None when it isn't an address or CIDR. ``ValueError`` when it can't be used.

    A network of IPv4 addresses inside IPv6 is the IPv4 network, as an address is read
    when it is checked; a wider IPv6 network is refused. A number-shaped host
    (``127.1``, ``2130706433``) is one address.
    """
    try:
        network = ipaddress.ip_network(text, strict=False)
    except ValueError:
        try:
            literal = _literal_address(_plain_host(text))
        except DestinationRefusedError as exc:
            raise ValueError(text) from exc
        if literal is None:
            return None
        network = ipaddress.ip_network(str(literal))
    if isinstance(network, ipaddress.IPv6Network):
        if network.network_address.ipv4_mapped is not None:
            return ipaddress.IPv4Network((network.network_address.ipv4_mapped, network.prefixlen - 96))
        if network.supernet_of(_IPV4_IN_IPV6):
            raise ValueError(text)  # those addresses are read as IPv4, so this doesn't mean what it says
    return network


@lru_cache(maxsize=8)
def _parse_allowlist(raw: str, setting: str = NOTIFY_ALLOWLIST) -> tuple[frozenset[str], tuple[IpNetwork, ...]]:
    hosts: set[str] = set()
    networks: list[IpNetwork] = []
    for entry in raw.split(","):
        text = entry.strip().lower().rstrip(".")
        if not text:
            continue
        try:
            network = _allowlist_network(text)
            if network is not None:
                networks.append(network)
            elif _ALLOWLIST_HOST.fullmatch(text) is not None:
                hosts.add(text)
            else:
                raise ValueError(text)
        except ValueError:
            logger.warning("%s: ignoring %r: not a host name, address or CIDR", setting, entry.strip())
    return frozenset(hosts), tuple(networks)


def _allowed_by(setting: str) -> tuple[frozenset[str], tuple[IpNetwork, ...]]:
    return _parse_allowlist(getattr(settings, setting.lower()), setting)


def warn_about_unusable_allowlist() -> None:
    """Called at startup: an entry that can't be used fails closed, and the log is the only place that says so."""
    _allowed_by(NOTIFY_ALLOWLIST)
    _allowed_by(MCP_ALLOWLIST)


def _install_allows(address: IpAddress, networks: tuple[IpNetwork, ...]) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address.version == network.version and address in network for network in networks)


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


def _lookup(host: str) -> list[str]:
    """Every address ``host`` resolves to. OSError when it doesn't; refused when it can't even be asked."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except UnicodeError as exc:  # a label over 63 characters, an empty one
        raise DestinationRefusedError from exc
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _known_address(name: str) -> IpAddress | None:
    """What ``name`` is without asking DNS: the address it is written as, or a local name's. None for any other name."""
    literal = _literal_address(name)
    if literal is not None:
        return literal
    # RFC 6761: never a question for DNS, and always loopback.
    local = _LOCAL_NAMES.get(name) or ("127.0.0.1" if name.endswith(".localhost") else None)
    return None if local is None else ipaddress.ip_address(local)


def _install_exceptions(allowlist: str) -> tuple[frozenset[str], tuple[IpNetwork, ...]]:
    """What ``allowlist`` allows for the tenant in context. ``NOTIFY_ALLOWED_PRIVATE_DESTINATIONS`` is for the install's own services, so only its own tenant."""
    if allowlist == NOTIFY_ALLOWLIST and not is_install_tenant():
        return frozenset(), ()
    return _allowed_by(allowlist)


def _known_addresses(name: str, allowlist: str = NOTIFY_ALLOWLIST) -> list[str] | None:
    """``_known_address`` as a list, or None for a name to ask DNS about.

    Raises ``DestinationRefusedError`` when that is internal and this install hasn't allowed it.
    """
    known = _known_address(name)
    if known is None:
        return None
    allowed_hosts, allowed_networks = _install_exceptions(allowlist)
    if name not in allowed_hosts and _is_internal(known) and not _install_allows(known, allowed_networks):
        raise DestinationRefusedError
    return [str(known)]


def allowed_addresses(host: str, allowlist: str = NOTIFY_ALLOWLIST) -> list[str]:
    """The addresses to connect to for ``host``. Blocks on DNS: for a worker thread.

    Raises ``DestinationRefusedError`` when any of them is internal and this
    install hasn't allowed it, ``OSError`` when the name doesn't resolve. Every
    address has to pass: a name answering with one public and one private
    address is refused.
    """
    name = _plain_host(host)
    known = _known_addresses(name, allowlist)
    if known is not None:
        return known
    addresses = _lookup(name)
    if not addresses:
        raise OSError(f"no address for {name}")
    allowed_hosts, allowed_networks = _install_exceptions(allowlist)
    if name in allowed_hosts:
        return addresses
    for text in addresses:
        try:
            address = ipaddress.ip_address(text)
        except ValueError as exc:
            raise DestinationRefusedError(after_lookup=True) from exc
        if _is_internal(address) and not _install_allows(address, allowed_networks):
            raise DestinationRefusedError(after_lookup=True)
    return addresses


def install_mail_addresses(host: str) -> list[str]:
    """The addresses to connect to for the install's own ``SMTP_HOST``. Blocks on DNS: for a worker thread.

    Nothing is refused for being internal: the operator set it. ``OSError`` when the
    name doesn't resolve, ``DestinationRefusedError`` when it can't be read as a host.
    """
    name = _plain_host(host)
    known = _known_address(name)
    if known is not None:
        return [str(known)]
    addresses = _lookup(name)
    if not addresses:
        raise OSError(f"no address for {name}")
    return addresses


def names_install_mail(host: str) -> bool:
    """Whether ``host`` is written as the install's ``SMTP_HOST``. Asks no DNS."""
    relay = settings.smtp_host.strip()
    return bool(relay) and _plain_host(host) == _plain_host(relay)


def _machine(text: str) -> IpAddress | str:
    """Where an address leads: any loopback or unspecified address is this machine, IPv4 inside IPv6 (mapped or 6to4) the IPv4 it is."""
    address = ipaddress.ip_address(text.partition("%")[0])
    if isinstance(address, ipaddress.IPv6Address):
        address = address.ipv4_mapped or address.sixtofour or address
    return "this machine" if address.is_loopback or address.is_unspecified else address


def reaches_install_mail(addresses: list[str]) -> bool:
    """Whether any of ``addresses`` is one the install's ``SMTP_HOST`` resolves to. Blocks on DNS: for a worker thread.

    ``OSError`` when ``SMTP_HOST`` doesn't resolve right now: the caller can't tell, so it doesn't send.
    """
    relay = settings.smtp_host.strip()
    if not relay:
        return False
    relay_machines = {_machine(text) for text in within_lookup_limit(install_mail_addresses, relay)}
    return any(_machine(text) in relay_machines for text in addresses)


def within_lookup_limit(lookup: Callable[[str], list[str]], host: str) -> list[str]:
    """``lookup(host)`` from a worker thread, on the lookup pool, up to the limit. ``OSError`` too when DNS takes too long."""
    future = _LOOKUP_POOL.submit(contextvars.copy_context().run, lookup, host)  # the check reads the tenant, and a pool thread has no context of its own
    try:
        return future.result(_LOOKUP_TIMEOUT_SECONDS)
    except concurrent.futures.TimeoutError as exc:
        future.cancel()
        raise LookupTimedOutError(f"no answer for {host}") from exc


async def _allowed_addresses(host: str, allowlist: str = NOTIFY_ALLOWLIST) -> list[str]:
    """``allowed_addresses`` off the event loop, on the lookup pool, up to the limit. ``OSError`` too when DNS takes too long."""
    try:
        return await asyncio.wait_for(
            asyncio.wrap_future(_LOOKUP_POOL.submit(contextvars.copy_context().run, allowed_addresses, host, allowlist)), _LOOKUP_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        raise LookupTimedOutError(f"no answer for {host}") from exc


def _url_host(url: object) -> str:
    """The host httpx would connect to for this URL (the parser that sends is the one that checks).

    Refused unless it is an http(s) URL with a host.
    """
    if not isinstance(url, str):
        raise DestinationRefusedError
    try:
        parsed = httpx.URL(trimmed(url))
    except (httpx.InvalidURL, TypeError, UnicodeError) as exc:
        raise DestinationRefusedError from exc
    if parsed.scheme not in ("http", "https") or not parsed.raw_host:
        raise DestinationRefusedError
    return parsed.raw_host.decode("ascii")


async def check_host(host: object, allowlist: str = NOTIFY_ALLOWLIST) -> None:
    """Before a send: ``DestinationRefusedError`` for a host this install doesn't send to, ``OSError`` for one that doesn't resolve."""
    if not isinstance(host, str):
        raise DestinationRefusedError
    await _allowed_addresses(host, allowlist)


async def check_url(url: object, allowlist: str = NOTIFY_ALLOWLIST) -> None:
    """``check_host`` for the host of an http(s) URL. Anything but an http(s) URL with a host is refused."""
    await check_host(_url_host(url), allowlist)


def _holds_only_host_text(name: str) -> bool:
    """Whether a plain host is written with host characters alone: a name or IPv4 address, or an IPv6 address."""
    if _HOST_TEXT.fullmatch(name) is not None:
        return True
    try:
        ipaddress.IPv6Address(name)
    except ValueError:
        return False
    return True


def _check_saved_host(key: str, host: object) -> None:
    """A save's check: only host characters, and not an internal address or local name. No DNS question is asked."""
    if not isinstance(host, str):
        raise DestinationRefusedError
    if names_another_host(host):  # it isn't refused for where it is: this says what to type
        raise ChannelConfigError(key, f"{key}: {ANOTHER_DOMAIN_MESSAGE}")
    name = _plain_host(host)
    if not _holds_only_host_text(name):
        raise ChannelConfigError(key, f"{key} must be a host name; put the port in smtp_port")
    _known_addresses(name)


def check_destinations(config: Mapping[str, Any], channel_type: str | None = None) -> None:
    """Raises ``DestinationNotAllowedError``, naming the field, when a config about to be saved sends somewhere refused.

    Checks the keys ``channel_type``'s dispatcher sends to (any destination name
    for another type) that are given. Only addresses and local names: a name is
    looked up at send, never here, since the answer would say which internal names
    exist. A missing mail server isn't checked either: it is the dispatcher's
    default, localhost:587, and the send checks that. What isn't an http(s) URL
    where one belongs is a ``ChannelConfigError``: it says what to type, not that the
    place is refused.
    """
    destinations = DISPATCHER_DESTINATIONS.get(channel_type or "", DESTINATION_KEYS)
    for key, value in readable_config(dict(config), channel_type).items():
        name = key.lower()
        if name not in destinations or value is None or value == "":
            continue
        try:
            if name in _URL_KEYS:
                try:
                    host = _url_host(value)
                except DestinationRefusedError:
                    raise ChannelConfigError(key, f"{key} must be an http:// or https:// URL") from None
                _known_addresses(_plain_host(host))
            elif name in _HOST_KEYS:
                _check_saved_host(key, value)
        except DestinationRefusedError as exc:
            raise DestinationNotAllowedError(key) from exc


def check_mcp_server_url(url: object) -> None:
    """A registration's check of an external MCP server's URL, before anything connects, as ``check_destinations`` is a save's.

    ``ChannelConfigError`` when it isn't an http(s) URL, ``DestinationNotAllowedError`` when it is
    written as an internal address or local name. No DNS question is asked: a name is checked
    when it is connected to, where refused and not found read the same.
    """
    try:
        host = _url_host(url)
    except DestinationRefusedError:
        raise ChannelConfigError("url", "url must be an http:// or https:// URL") from None
    try:
        _known_addresses(_plain_host(host), MCP_ALLOWLIST)
    except DestinationRefusedError as exc:
        raise DestinationNotAllowedError("url", MCP_ALLOWLIST) from exc


def names_internal_mcp_server(url: object) -> bool:
    """Whether an MCP server's URL says something about the inside of the install: an internal
    address or local name, one the install lists, or a name under a top-level domain only an
    inside network has. Asks no DNS. True for what can't be read as a URL."""
    try:
        name = _plain_host(_url_host(url))
        known = _known_address(name)
    except DestinationRefusedError:
        return True
    allowed_hosts, allowed_networks = _allowed_by(MCP_ALLOWLIST)
    return (
        name in allowed_hosts
        or (known is not None and (_is_internal(known) or _install_allows(known, allowed_networks)))
        or name.rsplit(".", 1)[-1] in _INSIDE_TLDS
    )


# ---------------------------------------------------------------------------
# The connection
# ---------------------------------------------------------------------------


# One POST to a channel's URL, each step just inside the client's 10 s: the lookup's 5 s, connecting,
# writing the headers and the body, and the answer. A Test's lookup before it comes on top, and
# the rest of /api/ keeps nginx's 60 s.
_ANSWER_LIMIT_SECONDS = 45.0
_DISCARD_BYTES = 64 * 1024  # of an answer's body: far above an ordinary answer
_DISCARD_CHUNKS = 64  # each costs the event loop a parse, and a clock can't cut one, so one-byte chunks can't be left to the other two
_DISCARD_SECONDS = 2.0


class PinnedTransport(httpx.AsyncBaseTransport):
    """Connects only to an address it has just checked, with the URL's Host and TLS name kept.

    Looks the name up itself, so what is checked is what is connected to. The
    request's Host header was set from the URL when it was built, and
    ``sni_hostname`` is what TLS sends and checks the certificate against. The next
    address is tried when one can't be connected to, each with a share of the
    client's connect limit, so all of them together stay within it.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None, allowlist: str = NOTIFY_ALLOWLIST) -> None:
        self._inner = inner or httpx.AsyncHTTPTransport()  # SSL_CERT_FILE still works; a given transport skips env proxies
        self._allowlist = allowlist

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        started = monotonic()
        try:
            addresses = await _allowed_addresses(host, self._allowlist)
        except OSError as exc:
            raise httpx.ConnectError("The name didn't resolve", request=request) from exc
        timeouts = request.extensions.get("timeout") or {}
        limit = timeouts.get("connect")
        request.extensions = {**request.extensions, "sni_hostname": host}
        last_error: httpx.TransportError | None = None
        for position, address in enumerate(addresses):
            if limit is not None:
                left = limit - (monotonic() - started)
                request.extensions["timeout"] = {
                    **timeouts, "connect": max(left, _MIN_CONNECT_SECONDS) / (len(addresses) - position),
                }
            request.url = request.url.copy_with(host=address)
            try:
                return await self._inner.handle_async_request(request)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:  # no route, or dropped: try the next address
                last_error = exc
        assert last_error is not None  # noqa: S101 - addresses is never empty
        raise last_error

    async def aclose(self) -> None:
        await self._inner.aclose()


class _StatusOnlyTransport(PinnedTransport):
    """Reads an answer's status, a bounded start of its body, thrown away, and shuts the connection.

    The HTTP layer holds headers to 100 KiB. A body is the only part with no limit, and httpx reads a whole
    one into memory, so this one is never kept. Closing at the status alone would cut a receiver that
    answers first and is still writing, and one that stops on a disconnect would lose the alert while this
    says delivered, so an ordinary short answer is read to its end. What happens after the status changes nothing, whatever it raises: the status is the answer.
    """

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        answer = await super().handle_async_request(request)
        try:
            with contextlib.suppress(Exception):  # a bad TLS record raises ssl.SSLError, which httpx leaves as it is here
                await asyncio.wait_for(_discard_start_of(answer), _DISCARD_SECONDS)
        finally:
            await answer.aclose()
        return httpx.Response(answer.status_code)


async def _discard_start_of(answer: httpx.Response) -> None:
    left = _DISCARD_BYTES
    chunks_left = _DISCARD_CHUNKS
    async with contextlib.aclosing(answer.stream.__aiter__()) as chunks:  # type: ignore[union-attr]  # a transport's response has an async stream
        async for chunk in chunks:
            left -= len(chunk)
            chunks_left -= 1
            if left <= 0 or chunks_left <= 0:
                return


def delivery_client(timeout: float = 10.0, allowlist: str = NOTIFY_ALLOWLIST, *, status_only: bool = False) -> httpx.AsyncClient:
    """The HTTP client a channel or an external MCP server is reached with: pinned to checked addresses, and a redirect is an answer, not a new place to send."""
    transport_type = _StatusOnlyTransport if status_only else PinnedTransport
    return httpx.AsyncClient(timeout=timeout, transport=transport_type(allowlist=allowlist), follow_redirects=False)


async def within_answer_limit(request: Awaitable[httpx.Response]) -> httpx.Response:
    """``request``, held to ``_ANSWER_LIMIT_SECONDS`` overall: each read has its own timeout, but headers sent a byte at a time reset it for ever."""
    try:
        return await asyncio.wait_for(request, _ANSWER_LIMIT_SECONDS)
    except asyncio.TimeoutError:
        raise httpx.ReadTimeout("no whole answer in time") from None
