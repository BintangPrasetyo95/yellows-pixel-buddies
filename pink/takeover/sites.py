"""Turn a plain "open <website>" request into the address to open.

Only ever pass the user's own typed or spoken words: never model output, chat history or text read from the screen.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

_SITES = {
    "youtube": ("YouTube", "https://www.youtube.com"),
    "youtube music": ("YouTube Music", "https://music.youtube.com"),
    "github": ("GitHub", "https://github.com"),
    "gmail": ("Gmail", "https://mail.google.com"),
    "claude": ("Claude", "https://claude.ai"),
    "chatgpt": ("ChatGPT", "https://chatgpt.com"),
    "whatsapp web": ("WhatsApp Web", "https://web.whatsapp.com"),
    "reddit": ("Reddit", "https://www.reddit.com"),
}
_REQUEST = re.compile(
    r"(?:/takeover +)?(?:(?:pink|please),? +)*(?:open|go to|visit) +(?P<site>.+?)(?: +please[.!]?)?", re.IGNORECASE)
# The whole network part, so a user name, password, port or IPv6 address never matches. The last label starts with a
# letter, which rules out IPv4 addresses in every notation.
_PLAIN_HOST = re.compile(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", re.IGNORECASE | re.ASCII)


def _is_plain_https(address: str) -> bool:
    # Checked first because urlsplit silently drops tabs and newlines. A quote could end the browser's %1 argument.
    if not address.isprintable() or any(c in ' \\"' for c in address):
        return False
    try:
        parts = urlsplit(address)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(_PLAIN_HOST.fullmatch(parts.netloc))


def simple_site_url(user_request: str) -> str:
    """The https address if the whole request is "open / go to / visit <site>", else ""."""
    match = _REQUEST.fullmatch((user_request or "").strip())
    if not match:
        return ""
    site = match["site"]
    if site.lower().startswith("https://"):
        return site if _is_plain_https(site) else ""   # unchanged: trimming punctuation could change where it leads
    name = site[:-1] if site[-1] in ".!" else site
    return _SITES.get(name.lower(), ("", ""))[1]


def site_name(url: str) -> str:
    """A name safe to say and log: the site's own if it is in the table, never the address."""
    return next((name for name, address in _SITES.values() if address == url), "the website")
