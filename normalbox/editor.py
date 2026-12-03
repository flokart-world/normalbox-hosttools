"""Gives the URLs of the editor that serve-web runs in the box, and checks that it responds."""

import urllib.error
import urllib.request

_REQUEST_TIMEOUT_IN_SECONDS = 5


def editor_url(port: int, *, host: str = "localhost") -> str:
    """Returns the URL of the editor on `port`."""
    return f"http://{host}:{port}/"


def token_url(port: int, token: str, *, host: str = "localhost") -> str:
    """Returns the URL that gives `token` to the editor on `port`."""
    return f"{editor_url(port, host=host)}?tkn={token}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def editor_responds(port: int, token: str) -> bool:
    """Returns whether the editor on `port` accepts `token` and serves the workbench."""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        # The check uses the address that the port is published on, because
        # localhost can resolve to ::1 first.
        status = opener.open(
            token_url(port, token, host="127.0.0.1"),
            timeout=_REQUEST_TIMEOUT_IN_SECONDS,
        ).status
    except urllib.error.HTTPError as http_error:
        status = http_error.code
    except OSError:
        return False
    # On VS Code 1.148.0, serve-web returned 202 while it downloaded the
    # server, and then a redirect to the workbench.
    return status in (200, 302)
