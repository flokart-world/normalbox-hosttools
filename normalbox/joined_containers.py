"""Options of the containers that normalbox runs in the network namespace of another container."""

from .container_runtime import CONTAINER_RUNTIME


def build_joined_container_options(container: str) -> list[str]:
    """Returns the options of docker run for a container that joins the network of `container`.

    The new container gets no capability, no way to gain a privilege and a
    read-only root file system.
    """
    return [
        "--network",
        f"container:{container}",
        "--runtime",
        CONTAINER_RUNTIME,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
    ]
