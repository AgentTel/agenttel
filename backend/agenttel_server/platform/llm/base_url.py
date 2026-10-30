"""An LLM base_url: what can be saved, and what can be shown.

``base_url`` decides where the install's API key is sent, and a gateway can take its
key in the path or query, so only the platform admin reads it. ``clean_base_url`` is
the check on what a person saves. A value from the environment or an older row never
went through it, so ``without_userinfo`` is what lets one be shown to that admin.

``client_url`` is what a provider's SDK is given. An SDK joins its own path onto the
base URL as text, so a query in it would swallow that path: the query goes to the SDK
separately, as ``default_query``, and reaches the server on every call.
"""

from __future__ import annotations

import re
from collections import Counter
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import httpx


def _authority(url: str) -> str:
    """The text before the path, as typed. ``httpx.URL.host`` can't be used: it reads a non-ASCII host as punycode."""
    return re.split(r"[/?#]", url.split("//", 1)[1], maxsplit=1)[0]


def clean_base_url(value: str) -> str:
    """``value`` trimmed, ready to save, or ``ValueError`` with a sentence that doesn't repeat it. ``""`` clears it."""
    url = value.strip()
    if not url:
        return url
    scheme, separator, rest = url.partition("://")
    url = f"{scheme.lower()}{separator}{rest}"
    if not url.startswith(("http://", "https://")):
        raise ValueError("base_url must start with http:// or https://")
    try:
        parsed = httpx.URL(url)  # as the provider's client will parse it; its message repeats the input
    except (httpx.InvalidURL, UnicodeError):
        raise ValueError("base_url isn't a valid URL") from None
    authority = _authority(url)
    # A login doesn't belong in a URL, and "https://api.openai.com@host" is host.
    if "@" in authority:
        raise ValueError("base_url can't carry a user name or password; put the key in api_key")
    if not parsed.raw_host:
        raise ValueError("base_url needs a host")
    if not authority.isascii():
        raise ValueError("base_url's host must be ASCII; write an international name in punycode (xn--)")
    if any(char.isspace() or char == "\\" for char in authority):
        raise ValueError("base_url's host can't hold a space or a backslash")
    if "#" in url:
        raise ValueError("base_url can't hold a fragment (#): nothing after it would reach the server")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError("base_url's port must be between 1 and 65535")
    if max(Counter(key for key, _ in parse_qsl(parsed.query.decode("ascii"), keep_blank_values=True)).values(), default=0) > 1:
        raise ValueError("base_url's query can't give a key more than once")
    return url.rstrip("/")


def client_url(value: str) -> tuple[str | None, dict[str, str] | None]:
    """``(base_url, default_query)`` for a provider's SDK. ``(None, None)`` when no base URL is set: the provider's own.

    An older value can hold a fragment, which goes no further. One that can't be read goes
    to the SDK as it is, and the SDK's connection fails as it would have.
    """
    url = value.strip()
    if not url:
        return None, None
    try:
        parts = urlsplit(url)
    except ValueError:
        return url, None
    if not parts.query and not parts.fragment and not url.endswith("?"):
        return url, None
    base = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return base, dict(parse_qsl(parts.query, keep_blank_values=True)) or None


def without_userinfo(value: str) -> str | None:
    """``value`` as typed but for any user name or password, for a value that never went through ``clean_base_url``.

    None when it can't be read as a URL with a host: no provider could use it, and
    whatever it holds could be the password. ``""`` stays ``""``: no base URL is set.
    """
    url = value.strip()
    if not url:
        return ""
    try:
        if not httpx.URL(url).raw_host or "//" not in url:
            return None
    except (httpx.InvalidURL, UnicodeError):
        return None
    authority = _authority(url)
    if "@" not in authority:
        return url
    start = url.index("//") + 2
    return url[:start] + authority.rpartition("@")[2] + url[start + len(authority):]
