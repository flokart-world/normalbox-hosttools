"""Builds the grants of the tests, with a flavor that each test can replace."""

from normalbox.flavors import Flavor
from normalbox.trust import WorkspaceGrant

VSCODE_ONLY_FLAVOR = Flavor(app_name="vscode")


def make_grant(**fields) -> WorkspaceGrant:
    """Returns the grant with `fields`.

    The flavor of the grant is VSCODE_ONLY_FLAVOR unless `fields` gives one.
    """
    return WorkspaceGrant(**{"flavor": VSCODE_ONLY_FLAVOR, **fields})
