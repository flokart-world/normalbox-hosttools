from dataclasses import dataclass

# `AppEndpoint.app_url` names no port, so a client asks for the port of the
# scheme http.
APP_URL_PORT = 80


@dataclass(frozen=True, kw_only=True)
class AppEndpoint:
    """Where a client on the host finds the app of a workspace.

    No name service of the host connects `app_host` to the box. Only the app
    gateway of the workspace does, so a client must send its request for the
    app to the gateway as to a proxy.
    """

    app_host: str
    gateway_port: int

    @property
    def gateway_socket_address(self) -> tuple[str, int]:
        return ("127.0.0.1", self.gateway_port)

    @property
    def gateway_url(self) -> str:
        ip_address, port = self.gateway_socket_address
        return f"http://{ip_address}:{port}"

    @property
    def app_url(self) -> str:
        return f"http://{self.app_host}/"
