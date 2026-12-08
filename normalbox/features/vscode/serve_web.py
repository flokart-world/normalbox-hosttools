import urllib.error
import urllib.request

_REQUEST_TIMEOUT_IN_SECONDS = 5


def server_url(*, port: int, host: str = "localhost") -> str:
    return f"http://{host}:{port}/"


def token_url(*, port: int, token: str, host: str = "localhost") -> str:
    return f"{server_url(port=port, host=host)}?tkn={token}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def responds(*, port: int, token: str) -> bool:
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        # The check uses the address that the port is published on, because
        # localhost can resolve to ::1 first.
        status = opener.open(
            token_url(port=port, token=token, host="127.0.0.1"),
            timeout=_REQUEST_TIMEOUT_IN_SECONDS,
        ).status
    except urllib.error.HTTPError as http_error:
        status = http_error.code
    except OSError:
        return False
    # On VS Code 1.148.0, serve-web returned 202 while it downloaded the
    # server, and then a redirect to the workbench.
    return status in (200, 302)
