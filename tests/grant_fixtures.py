from normalbox.trust import WorkspaceGrant
from tests.flavor_fixtures import VSCODE_ONLY_FLAVOR


def make_grant(**fields) -> WorkspaceGrant:
    return WorkspaceGrant(**{"flavor": VSCODE_ONLY_FLAVOR, **fields})
