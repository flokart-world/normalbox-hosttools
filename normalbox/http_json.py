import json
import urllib.error
import urllib.request

from .errors import CommandError

_REQUEST_TIMEOUT_IN_SECONDS = 30


def fetch_json(url: str) -> object:
    try:
        with urllib.request.urlopen(url, timeout=_REQUEST_TIMEOUT_IN_SECONDS) as response:
            return json.load(response)
    except (urllib.error.URLError, OSError, ValueError) as fetch_error:
        raise CommandError(f"cannot read {url}: {fetch_error}") from None
