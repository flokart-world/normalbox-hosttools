"""The container of the proxy of the app gateway.

The proxy is Squid. `image/squid.conf` is its configuration, which is the
same for every workspace.
"""

from pathlib import Path

from ... import shared_images
from ...container_runtime import CONTAINER_RUNTIME
from ...docker_client import DockerClient

_CONTEXT = Path(__file__).parent / "image"
_TAG = "normalbox-app-gateway-proxy"
_CONFIG_TARGET = "/etc/normalbox/squid.conf"
_COMMAND = ("squid", "-N", "-f", _CONFIG_TARGET)
# Squid 7.6 used about 150 MiB of memory with the limit 1048576 of a
# container, and about 10 MiB with the limits 1024 and 4096.
#
# Each connection that Squid relays takes 2 file descriptors. Chrome
# 158.0.8127.107 opens at most 128 connections through a proxy in each of
# its 2 socket pools (`g_max_sockets_per_proxy_chain` in
# net/socket/client_socket_pool_manager.cc), and the policy
# MaxConnectionsPerProxy raises this number to 256 at most. So 1 Chrome takes
# at most 1024 file descriptors of Squid. A profile can have more than 1
# Chrome at a time. The limit allows 4 of them, and Squid uses no more memory
# with it than with the limit for 1 Chrome.
_FILE_DESCRIPTOR_LIMIT = 4096

PORT = 3128
# In this header field of a response that Squid wrote itself, Squid names why
# it did not forward the response of the destination.
ERROR_FIELD_NAME = "X-Squid-Error"


def build(*, no_cache: bool, docker_client: DockerClient) -> str:
    """Builds the image through `docker_client`, and returns its ID."""
    return shared_images.build(
        context=_CONTEXT, tag=_TAG, no_cache=no_cache, docker_client=docker_client
    )


def build_compose_service() -> dict:
    """Returns the Compose service of the proxy, without its image."""
    return {
        "command": list(_COMMAND),
        "user": shared_images.NOBODY_USER,
        "runtime": CONTAINER_RUNTIME,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "read_only": True,
        "ulimits": {"nofile": _FILE_DESCRIPTOR_LIMIT},
    }
