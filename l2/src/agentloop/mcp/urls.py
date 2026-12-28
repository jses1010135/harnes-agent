"""What may be shown of a server's URL, which can hold credentials: scheme, host and port."""

import re
from urllib.parse import quote, unquote, urlsplit

_URL = re.compile(r"https?://[^\s'\"<>\\]+", re.IGNORECASE)
_MIN_SECRET = 4  # anything shorter would be cut out of ordinary words


def origin_of(url: str) -> str:
    try:
        parts = urlsplit(url)
        port = "" if parts.port is None else f":{parts.port}"
    except ValueError:
        return "(a URL that cannot be read)"
    host = parts.hostname or ""
    return f"{parts.scheme}://{f'[{host}]' if ':' in host else host}{port}"


def _secrets(url: str) -> list[str]:
    """What a text could repeat of url without the rest of it, the longest first."""
    parts = urlsplit(url)
    userinfo, _, _ = parts.netloc.rpartition("@")
    name, _, password = userinfo.partition(":")
    found = {userinfo, password or name, parts.query, parts.fragment,
             *(field.partition("=")[2] or field for field in parts.query.split("&"))}
    found |= {unquote(text) for text in found} | {quote(unquote(text), safe="") for text in found}
    return sorted((text for text in found if len(text) >= _MIN_SECRET), key=len, reverse=True)


def without_secrets(text: str, url: str) -> str:
    """text, with every web address in it cut to its origin, and nothing secret of url."""
    text = _URL.sub(lambda found: origin_of(found[0]), text)
    for secret in _secrets(url):
        text = text.replace(secret, "…")
    return text
