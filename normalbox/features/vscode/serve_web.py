import http.client
from typing import NamedTuple

from ...app_endpoint import AppEndpoint

_REQUEST_TIMEOUT_IN_SECONDS = 5


def token_url(*, endpoint: AppEndpoint, token: str) -> str:
    return f"{endpoint.app_url}?tkn={token}"


class _StatusLine(NamedTuple):
    status: int
    reason_phrase: str


def _get_status_line(*, endpoint: AppEndpoint, url: str) -> _StatusLine:
    """Returns the status line of the response to a GET request for `url` of the app.

    Does not follow a redirect.
    """
    connection = http.client.HTTPConnection(
        *endpoint.gateway_socket_address, timeout=_REQUEST_TIMEOUT_IN_SECONDS
    )
    try:
        connection.request("GET", url)
        response = connection.getresponse()
        return _StatusLine(status=response.status, reason_phrase=response.reason)
    finally:
        connection.close()


def find_response_failure(*, endpoint: AppEndpoint, token: str) -> str | None:
    try:
        status_line = _get_status_line(
            endpoint=endpoint, url=token_url(endpoint=endpoint, token=token)
        )
    except (OSError, http.client.HTTPException) as request_error:
        # The text of some of these errors does not tell what failed, so the
        # name of the class goes with it.
        return (
            f"the request for the app failed with {type(request_error).__name__}: {request_error}"
        )
    # On VS Code 1.148.0, serve-web returned 202 while it downloaded the
    # server, and then a redirect to the workbench.
    if status_line.status in (200, 302):
        return None
    return (
        "the response to the request for the app has the status"
        f" {status_line.status} {status_line.reason_phrase}"
    )
