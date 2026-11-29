"""Reads `trust.yaml`, which holds the grants of the host.

Only the person on the host writes this file, so it is trusted input. The
reader still rejects unknown keys and malformed values, because a typing
mistake must stop the command instead of changing a grant without notice.
"""

import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from pathlib import Path
from types import MappingProxyType

import yaml

from . import APP_DIR_NAME
from .errors import CommandError
from .files import read_regular_file
from .names import NAME_RE, NAME_RULE
from .xdg import config_home

TRUST_FILE_NAME = "trust.yaml"
MAX_TRUST_BYTES = 64 * 1024
MAX_SECRET_BYTES = 4 * 1024

# trust.yaml holds no credential, so other users may read it.
_TRUST_FORBIDDEN_MODE = stat.S_IWGRP | stat.S_IWOTH
_SECRET_FORBIDDEN_MODE = stat.S_IRWXG | stat.S_IRWXO


def trust_path() -> Path:
    """Returns the path of `trust.yaml` of the current user."""
    return config_home() / APP_DIR_NAME / TRUST_FILE_NAME


def _read_owned_file(path: Path, *, forbidden_mode: int, limit: int) -> bytes:
    """Returns the content of `path`.

    Raises CommandError unless the file is a regular file of at most `limit`
    bytes that the current user owns and that has no bit of `forbidden_mode`.
    """
    owned_file = read_regular_file(path, limit=limit, follow_links=True)
    if owned_file.status.st_uid != os.getuid():
        raise CommandError(f"{path} must be owned by the current user")
    if owned_file.status.st_mode & forbidden_mode:
        raise CommandError(f"{path} must not have the mode bits {forbidden_mode:04o}")
    return owned_file.data


class UpstreamType(Enum):
    """The form in which an upstream takes its secret."""

    BEARER = "bearer"


@dataclass(frozen=True)
class Upstream:
    """A service that the proxy relays to, with the secret that it adds."""

    name: str
    type: UpstreamType
    url: str
    secret_path: Path

    def read_secret(self) -> str:
        """Returns the secret of the upstream.

        The file holds the secret on 1 line. A newline at the end of the line
        is not part of the secret.

        Raises CommandError in the following cases:
        - The file cannot be opened, or is not a regular file.
        - The file is larger than MAX_SECRET_BYTES bytes.
        - The current user does not own the file, or another user can
          access it.
        - The file does not hold 1 line of UTF-8 text.
        """
        data = _read_owned_file(
            self.secret_path, forbidden_mode=_SECRET_FORBIDDEN_MODE, limit=MAX_SECRET_BYTES
        )
        try:
            text = data.decode("utf-8").removesuffix("\n")
        except UnicodeDecodeError:
            raise CommandError(f"{self.secret_path} is not UTF-8") from None
        if not text or "\n" in text:
            raise CommandError(f"{self.secret_path} must hold 1 line")
        return text


@dataclass(frozen=True)
class WorkspaceGrant:
    """A registered workspace and what the host grants to it."""

    name: str
    path: Path
    upstreams: Mapping[str, Upstream] = field(default_factory=dict)
    ssh_agent: Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "upstreams", MappingProxyType(dict(self.upstreams)))

    def select_upstreams(self, requested: Sequence[str]) -> tuple[Upstream, ...]:
        """Returns the upstreams in `requested`, in the order of the request.

        Raises CommandError when the host does not grant one of them.
        """
        denied = [name for name in requested if name not in self.upstreams]
        if denied:
            raise CommandError(
                f"{TRUST_FILE_NAME} does not grant workspace {self.name} the upstreams: "
                + ", ".join(repr(name) for name in denied)
            )
        return tuple(self.upstreams[name] for name in requested)


@dataclass(frozen=True)
class Cooldown:
    """How old a release must be before a run uses it.

    A release that is younger than this can still be withdrawn when it is
    found to be malicious.
    """

    vscode: timedelta = timedelta(days=3)
    nginx: timedelta = timedelta(days=7)


@dataclass(frozen=True)
class Trust:
    """The grants of the host."""

    home: Path | None = None
    dind_root: Path | None = None
    cooldown: Cooldown = Cooldown()
    workspaces: Mapping[str, WorkspaceGrant] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspaces", MappingProxyType(dict(self.workspaces)))

    def find_grant(self, directory: str) -> WorkspaceGrant:
        """Returns the grant of the workspace whose path is the real path of `directory`.

        Raises CommandError when `directory` is not a directory, or when no
        workspace has its real path. When a registered path that contains a
        symbolic link leads to `directory`, the error names the workspace and
        the real path to register.
        """
        real = os.path.realpath(directory)
        if not os.path.isdir(real):
            raise CommandError(f"{directory} is not a directory")
        for grant in self.workspaces.values():
            if os.fspath(grant.path) == real:
                return grant
        # The loop above found no exact match, so a registered path whose
        # real path matches must contain a symbolic link. The check runs here
        # and not in the parser, so the mistake stops only the workspace that
        # has it.
        for grant in self.workspaces.values():
            if os.path.realpath(grant.path) == real:
                raise CommandError(
                    f"path of workspace {grant.name} in {TRUST_FILE_NAME} must not contain "
                    f"a symbolic link. Register {real} instead."
                )
        raise CommandError(f"{real} is not the path of a workspace in {TRUST_FILE_NAME}")


def _check_keys(context: str, value: object, *, required: set[str], optional: set[str]) -> None:
    if not isinstance(value, dict):
        raise CommandError(f"{context} must be a mapping")
    unknown = sorted(repr(key) for key in value if key not in required | optional)
    if unknown:
        raise CommandError(f"{context} has unknown keys: {', '.join(unknown)}")
    missing = sorted(required - value.keys())
    if missing:
        raise CommandError(f"{context} must have the keys: {', '.join(missing)}")


def _check_name(context: str, name: object) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise CommandError(f"{context} has the name {name!r}. A name must have {NAME_RULE}.")
    return name


def _parse_path(context: str, value: object) -> Path:
    if not isinstance(value, str):
        raise CommandError(f"{context} must be a path")
    path = os.path.expanduser(value)
    # normpath keeps a leading '//', because POSIX lets a system give it a
    # meaning of its own.
    if not os.path.isabs(path) or os.path.normpath(path) != path or path.startswith("//"):
        raise CommandError(
            f"{context} must be an absolute path without '.', '..', '//' or a '/' at the end"
        )
    return Path(path)


_DAYS_RE = re.compile(r"([0-9]+)d")


def _parse_days(context: str, value: object) -> timedelta:
    # 0 is accepted without the unit, because it means the same in any unit.
    if value == 0 and type(value) is int:
        return timedelta()
    match = _DAYS_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise CommandError(f"{context} must be a number of days such as '3d', or 0")
    return timedelta(days=int(match[1]))


def _parse_cooldown(value: object) -> Cooldown:
    if value is None:
        return Cooldown()
    _check_keys("cooldown", value, required=set(), optional={"vscode", "nginx"})
    days = {key: _parse_days(f"cooldown.{key}", item) for key, item in value.items()}
    return Cooldown(**days)


def _named_entries(context: str, value: object) -> list[tuple[str, object]]:
    if value is None:
        return []
    if not isinstance(value, dict):
        raise CommandError(f"{context} must be a mapping")
    return [(_check_name(context, name), item) for name, item in value.items()]


def _parse_upstream(name: str, value: object) -> Upstream:
    context = f"upstream {name}"
    _check_keys(context, value, required={"type", "url", "secret"}, optional=set())
    try:
        upstream_type = UpstreamType(value["type"])
    except ValueError:
        values_text = ", ".join(sorted(member.value for member in UpstreamType))
        raise CommandError(f"type of {context} must be one of: {values_text}") from None
    url = value["url"]
    if not isinstance(url, str):
        raise CommandError(f"url of {context} must be a string")
    return Upstream(
        name=name,
        type=upstream_type,
        url=url,
        secret_path=_parse_path(f"secret of {context}", value["secret"]),
    )


def _parse_workspace(
    name: str,
    value: object,
    *,
    ssh_agents: Mapping[str, Path],
    upstreams: Mapping[str, Upstream],
) -> WorkspaceGrant:
    context = f"workspace {name}"
    _check_keys(context, value, required={"path"}, optional={"upstreams", "ssh_agent"})
    granted = value.get("upstreams")
    if granted is None:
        granted = []
    if not isinstance(granted, list):
        raise CommandError(f"upstreams of {context} must be a list")
    for index, upstream_name in enumerate(granted):
        if not isinstance(upstream_name, str) or upstream_name not in upstreams:
            raise CommandError(f"{context} has an undefined upstream: {upstream_name!r}")
        if upstream_name in granted[:index]:
            raise CommandError(f"{context} has the upstream {upstream_name!r} twice")
    agent_name = value.get("ssh_agent")
    if agent_name is not None and (not isinstance(agent_name, str) or agent_name not in ssh_agents):
        raise CommandError(f"{context} has an undefined ssh_agent: {agent_name!r}")
    return WorkspaceGrant(
        name=name,
        path=_parse_path(f"path of {context}", value["path"]),
        upstreams={granted_name: upstreams[granted_name] for granted_name in granted},
        ssh_agent=None if agent_name is None else ssh_agents[agent_name],
    )


def parse_trust(data: bytes) -> Trust:
    """Returns the grants that `data` describes.

    Raises CommandError when the data is not a valid `trust.yaml`.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as decode_error:
        raise CommandError(f"{TRUST_FILE_NAME} is not UTF-8: {decode_error}") from None
    try:
        document = yaml.safe_load(text)
    except Exception as load_error:
        raise CommandError(f"{TRUST_FILE_NAME} is not valid YAML: {load_error}") from None
    if document is None:
        return Trust()
    _check_keys(
        TRUST_FILE_NAME,
        document,
        required=set(),
        optional={"home", "dind_root", "cooldown", "ssh_agents", "upstreams", "workspaces"},
    )

    home = document.get("home")
    dind_root = document.get("dind_root")
    ssh_agents = {
        name: _parse_path(f"ssh_agent {name}", value)
        for name, value in _named_entries("ssh_agents", document.get("ssh_agents"))
    }
    upstreams = {
        name: _parse_upstream(name, value)
        for name, value in _named_entries("upstreams", document.get("upstreams"))
    }
    workspaces = {
        name: _parse_workspace(name, value, ssh_agents=ssh_agents, upstreams=upstreams)
        for name, value in _named_entries("workspaces", document.get("workspaces"))
    }
    owners: dict[Path, str] = {}
    for grant in workspaces.values():
        if grant.path in owners:
            raise CommandError(
                f"workspaces {owners[grant.path]} and {grant.name} have the same path"
            )
        owners[grant.path] = grant.name
    return Trust(
        home=None if home is None else _parse_path("home", home),
        dind_root=None if dind_root is None else _parse_path("dind_root", dind_root),
        cooldown=_parse_cooldown(document.get("cooldown")),
        workspaces=workspaces,
    )


def load_trust() -> Trust:
    """Returns the grants in `trust.yaml` of the current user.

    Raises CommandError in the following cases:
    - The file cannot be opened, or is not a regular file.
    - The file is larger than MAX_TRUST_BYTES bytes.
    - The current user does not own the file, or another user can write it.
    - The file is not a valid `trust.yaml`.
    """
    data = _read_owned_file(
        trust_path(), forbidden_mode=_TRUST_FORBIDDEN_MODE, limit=MAX_TRUST_BYTES
    )
    return parse_trust(data)
