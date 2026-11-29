"""Gives the URLs of the editor that serve-web runs in the box."""


def editor_url(port: int, *, host: str = "localhost") -> str:
    """Returns the URL of the editor on `port`."""
    return f"http://{host}:{port}/"


def token_url(port: int, token: str, *, host: str = "localhost") -> str:
    """Returns the URL that gives `token` to the editor on `port`."""
    return f"{editor_url(port, host=host)}?tkn={token}"
