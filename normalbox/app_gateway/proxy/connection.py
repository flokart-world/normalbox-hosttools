"""Connects to the proxy of the app gateway."""

import socket

_CONNECT_TIMEOUT_IN_SECONDS = 30


class ConnectError(Exception):
    """No connection to the proxy of the app gateway opened. The message tells why."""


def connect(socket_address: tuple[str, int]) -> socket.socket:
    """Returns a connection to the proxy at `socket_address`.

    The returned socket has no timeout. Raises ConnectError when no
    connection opens.
    """
    try:
        proxy_socket = socket.create_connection(socket_address, timeout=_CONNECT_TIMEOUT_IN_SECONDS)
    except OSError as connect_error:
        ip_address, port = socket_address
        raise ConnectError(
            f"the proxy of the app gateway at {ip_address}:{port} accepts no connection:"
            f" {connect_error}"
        ) from None
    # A tunnel and a response can stay idle for an unlimited time.
    proxy_socket.settimeout(None)
    return proxy_socket
