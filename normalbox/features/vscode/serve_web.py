import http.client

from ...app_endpoint import AppEndpoint

_REQUEST_TIMEOUT_IN_SECONDS = 5


def token_url(*, endpoint: AppEndpoint, token: str) -> str:
    return f"{endpoint.app_url}?tkn={token}"


def _get_status(*, endpoint: AppEndpoint, url: str) -> int:
    """Returns the status of a GET request for `url` of the app, without following a redirect."""
    connection = http.client.HTTPConnection(
        *endpoint.gateway_socket_address, timeout=_REQUEST_TIMEOUT_IN_SECONDS
    )
    try:
        connection.request("GET", url)
        return connection.getresponse().status
    finally:
        connection.close()


def responds(*, endpoint: AppEndpoint, token: str) -> bool:
    try:
        status = _get_status(endpoint=endpoint, url=token_url(endpoint=endpoint, token=token))
    except (OSError, http.client.HTTPException):
        return False
    # On VS Code 1.148.0, serve-web returned 202 while it downloaded the
    # server, and then a redirect to the workbench.
    return status in (200, 302)
