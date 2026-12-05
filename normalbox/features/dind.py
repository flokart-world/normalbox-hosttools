from .base import Feature


class DindFeature(Feature):
    """The Docker daemon that the host runs for the workspace."""

    name = "dind"
