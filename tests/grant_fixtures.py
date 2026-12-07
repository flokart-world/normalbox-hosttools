"""Builds the grants of the tests, with a flavor that each test can replace."""

from normalbox.trust import WorkspaceGrant
from tests.flavor_fixtures import VSCODE_ONLY_FLAVOR


def make_grant(**fields) -> WorkspaceGrant:
    """Returns the grant with `fields`.

    The flavor of the grant is VSCODE_ONLY_FLAVOR unless `fields` gives one.
    """
    return WorkspaceGrant(**{"flavor": VSCODE_ONLY_FLAVOR, **fields})
