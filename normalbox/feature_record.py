"""Records the features that a run of a workspace uses, for the cleanup after the run.

A cleanup must remove what the run started. config.yaml cannot give the
cleanup the features that the run used, because an attacker in the box can
change the file while the box runs. The record is in the state directory
of the workspace. The box cannot reach the directory, and the directory
remains after a stop of the host.
"""

import json
from collections.abc import Iterable
from pathlib import Path

from .errors import CommandError
from .files import PRIVATE_FILE_MODE, make_private_directory, write_atomically
from .workspace import Workspace

_RECORD_FILE_NAME = "features.json"


def feature_record_path(ws: Workspace) -> Path:
    """Returns the path of the record of the features of the run of `ws`."""
    return ws.state_dir / _RECORD_FILE_NAME


def write_feature_record(*, ws: Workspace, names: Iterable[str]) -> None:
    """Writes the record that the run of `ws` uses the features `names`."""
    make_private_directory(ws.state_dir)
    write_atomically(
        json.dumps(sorted(names)) + "\n", path=feature_record_path(ws), mode=PRIVATE_FILE_MODE
    )


def read_feature_record(ws: Workspace) -> frozenset[str]:
    """Returns the names of the features in the record of the run of `ws`.

    Returns no name when there is no record. A run writes the record before
    it starts a container, and a cleanup removes it only after every other
    step succeeded. So without the record, no part of a feature remains.

    Raises CommandError when the record cannot be read or is not valid.
    """
    path = feature_record_path(ws)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return frozenset()
    except (OSError, UnicodeDecodeError) as read_error:
        raise CommandError(f"cannot read {path}: {read_error}") from None
    try:
        names = json.loads(text)
    except json.JSONDecodeError as decode_error:
        raise CommandError(f"{path} is not valid JSON: {decode_error}") from None
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise CommandError(f"{path} must be a list of the names of features")
    return frozenset(names)


def remove_feature_record(ws: Workspace) -> None:
    """Removes the record of the run of `ws`, if it exists."""
    feature_record_path(ws).unlink(missing_ok=True)
