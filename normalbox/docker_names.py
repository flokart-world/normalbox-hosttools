"""The names that Docker has for what the host tools create for a workspace."""


def project_name(workspace_name: str) -> str:
    return f"normalbox-{workspace_name}"


def workspace_volume_name(*, workspace_name: str, volume_name: str) -> str:
    """Returns the name that Docker has for the volume `volume_name` of the workspace."""
    return f"{project_name(workspace_name)}_{volume_name}"


def feature_volume_name(*, workspace_name: str, feature_name: str, volume_name: str) -> str:
    """Returns the name that Docker has for the volume `volume_name` of a feature.

    `feature_name` must be an entry name. An entry name has no "_", so the
    volumes of 2 features have different names.
    """
    return workspace_volume_name(
        workspace_name=workspace_name, volume_name=f"feature_{feature_name}_{volume_name}"
    )
