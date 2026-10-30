"""An LLM base_url: what can be saved, and what can be shown.

``base_url`` decides where the install's API key is sent, and a gateway can take its
key in the path or query, so only the platform admin reads it. ``clean_base_url`` is
the check on what a person saves. A value from the environment or an older row never
went through it, so ``without_userinfo`` is what lets one be shown to that admin.
"""

from __future__ import annotations

import re

import httpx


def _authority(url: str) -> str:
    """The text before the path, as typed. ``httpx.URL.host`` can't be used: it reads a non-ASCII host as punycode."""
    return re.split(r"[/?#]", url.split("//", 1)[1], maxsplit=1)[0]


def clean_base_url(value: str) -> str:
    """``value`` trimmed, ready to save, or ``ValueError`` with a sentence that doesn't repeat it. ``""`` clears it."""
    url = value.strip()
    if not url:
        return url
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
    return url.rstrip("/")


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
