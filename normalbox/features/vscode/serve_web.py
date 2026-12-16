import http.client
from typing import NamedTuple

from ...app_endpoint import AppEndpoint
from ...app_gateway import proxy as app_gateway_proxy
from ...terminal_text import quote_untrusted_text

_REQUEST_TIMEOUT_IN_SECONDS = 5


def token_url(*, endpoint: AppEndpoint, token: str) -> str:
    return f"{endpoint.app_url}?tkn={token}"


class _ResponseHead(NamedTuple):
    status: int
    reason_phrase: str
    gateway_error: str | None


def _get_response_head(*, endpoint: AppEndpoint, url: str) -> _ResponseHead:
    """Returns the head of the response to a GET request for `url` of the app.

    Does not follow a redirect.
    """
    connection = http.client.HTTPConnection(
        *endpoint.gateway_socket_address, timeout=_REQUEST_TIMEOUT_IN_SECONDS
    )
    try:
        connection.request("GET", url)
        response = connection.getresponse()
        return _ResponseHead(
            status=response.status,
            reason_phrase=response.reason,
            gateway_error=response.getheader(app_gateway_proxy.ERROR_FIELD_NAME),
        )
    finally:
        connection.close()


def find_response_failure(*, endpoint: AppEndpoint, token: str) -> str | None:
    try:
        head = _get_response_head(endpoint=endpoint, url=token_url(endpoint=endpoint, token=token))
    except (OSError, http.client.HTTPException) as request_error:
        # An error of http.client can hold a line of the response.
        error_text = quote_untrusted_text(str(request_error))
        # The text of some of these errors does not tell what failed, so the
        # name of the class goes with it.
        return f"the request for the app failed with {type(request_error).__name__}: {error_text}"
    # On VS Code 1.148.0, serve-web returned 202 while it downloaded the
    # server, and then a redirect to the workbench.
    if head.status in (200, 302):
        return None
    failure = (
        "the response to the request for the app has the status"
        f" {head.status} {quote_untrusted_text(head.reason_phrase)}"
    )
    if head.gateway_error is None:
        return failure
    # A response of the app can also have this header field, so its value is
    # not trusted.
    gateway_error = quote_untrusted_text(head.gateway_error)
    # The status does not tell why the gateway answered in place of the app.
    return (
        f"{failure}, and the field {app_gateway_proxy.ERROR_FIELD_NAME} of the response has the"
        f" value {gateway_error}"
    )
