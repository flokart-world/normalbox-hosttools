"""Puts the origins of URLs in 1 form, so that 2 same origins are the same text."""

from urllib.parse import urlsplit


def extract_https_origin(url: str) -> str | None:
    """Returns the origin of `url` as `https://<host>` or `https://<host>:<port>`.

    The host is in lowercase, an IPv6 address is in brackets, and the port is
    omitted when it is 443. Returns None when `url` is not an https URL, has
    no host, or has a port that is not a number from 0 to 65535.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname:
        return None
    # hostname drops the brackets of an IPv6 address, which an origin keeps.
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"https://{host}" + ("" if port in (None, 443) else f":{port}")
