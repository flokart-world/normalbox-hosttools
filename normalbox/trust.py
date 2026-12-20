"""Reads `trust.yaml`, which holds the grants of the host.

Only the user on the host writes this file, so it is trusted input. The
reader still rejects unknown keys and malformed values, because a typing
mistake must stop the command instead of changing a grant without notice.
"""

import errno
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar, get_args

import yaml

from . import HOSTTOOLS_ROOT
from .entry_names import check_entry_name
from .errors import CommandError
from .features.base import GlobalScopedFeatureRegistry, UnscopedFeatureRegistry
from .files import read_regular_file
from .flavor import DEFAULT_FLAVOR_NAME, Flavor, parse_flavor
from .host_name import HostName
from .hosttools_dirs import (
    hosttools_config_dir,
    hosttools_data_dir,
    hosttools_runtime_dir,
    hosttools_state_dir,
)
from .origins import extract_https_origin
from .parsing import check_keys, check_mapping, parse_member, parse_path
from .terminal_text import quote_untrusted_path

TRUST_FILE_NAME = "trust.yaml"
MAX_TRUST_BYTES = 64 * 1024
MAX_SECRET_BYTES = 4 * 1024

# trust.yaml holds no credential, so other users may read it.
_TRUST_FORBIDDEN_MODE = stat.S_IWGRP | stat.S_IWOTH
_SECRET_FORBIDDEN_MODE = stat.S_IRWXG | stat.S_IRWXO


def trust_path() -> Path:
    return hosttools_config_dir() / TRUST_FILE_NAME


def _read_owned_file(path: Path, *, forbidden_mode: int, limit: int) -> bytes:
    owned_file = read_regular_file(path, limit=limit, follow_links=True)
    if owned_file.status.st_uid != os.getuid():
        raise CommandError(f"{quote_untrusted_path(path)} must be owned by the current user")
    if owned_file.status.st_mode & forbidden_mode:
        raise CommandError(
            f"{quote_untrusted_path(path)} must not have the mode bits {forbidden_mode:04o}"
        )
    return owned_file.data


@dataclass(frozen=True)
class BearerType:
    """The type bearer of an upstream, which adds the secret as `Authorization: Bearer <secret>`."""

    type_name: ClassVar[str] = "bearer"


@dataclass(frozen=True)
class CustomType:
    """The type custom of an upstream, which adds the secret as the value of the header `header`."""

    type_name: ClassVar[str] = "custom"
    header: str


@dataclass(frozen=True)
class CncfDistributionType:
    """The type cncf-distribution of an upstream, which is a registry of container images.

    The registry authenticates a request as the Token Authentication
    Specification of CNCF Distribution defines.
    """

    type_name: ClassVar[str] = "cncf-distribution"


UpstreamType = BearerType | CustomType | CncfDistributionType


_PORT_RE = re.compile(r"[0-9]{1,5}")
_MAX_PORT = 65535
_HTTPS_PORT = 443
_HTTPS_PREFIX = "https://"
_UPSTREAM_URL_RULE = "the form https://host[:port], with a lowercase host name and no path"


@dataclass(frozen=True)
class UpstreamUrl:
    """The URL of an upstream, which has no path."""

    host: HostName
    port: int = _HTTPS_PORT

    def __post_init__(self) -> None:
        if not 1 <= self.port <= _MAX_PORT:
            raise ValueError(f"invalid port: {self.port}")

    def __str__(self) -> str:
        if self.port == _HTTPS_PORT:
            return f"{_HTTPS_PREFIX}{self.host}"
        return f"{_HTTPS_PREFIX}{self.host}:{self.port}"

    @classmethod
    def parse(cls, text: str) -> "UpstreamUrl":
        """Returns the URL that `text` names.

        Raises ValueError when `text` has another form than `https://<host>`
        or `https://<host>:<port>`.
        """
        if not text.startswith(_HTTPS_PREFIX):
            raise ValueError(f"not an https URL: {text!r}")
        host, separator, port = text.removeprefix(_HTTPS_PREFIX).partition(":")
        if not separator:
            return cls(HostName(host))
        if not _PORT_RE.fullmatch(port):
            raise ValueError(f"invalid port: {port!r}")
        return cls(HostName(host), int(port))


class UpstreamAccess(Enum):
    """The way in which the box reaches an upstream."""

    # The box sends a request to `http://<name>/`.
    NAME = "name"
    # The box sends a request to the URL of the upstream, and the proxy
    # answers with a certificate from the CA of the run.
    INTERCEPT = "intercept"


@dataclass(frozen=True, kw_only=True)
class Upstream:
    name: str
    type: UpstreamType
    url: UpstreamUrl
    secret_path: Path
    read_only: bool = False
    access: UpstreamAccess = UpstreamAccess.NAME

    def __post_init__(self) -> None:
        # The registry answers with URLs of its own host, such as the URL of
        # an upload. A client follows them, so it reaches the proxy only when
        # the proxy intercepts that host.
        if (
            isinstance(self.type, CncfDistributionType)
            and self.access is not UpstreamAccess.INTERCEPT
        ):
            raise CommandError(
                f"upstream {self.name} has the type {CncfDistributionType.type_name},"
                f" so it must have access {UpstreamAccess.INTERCEPT.value}"
            )

    def read_secret(self) -> str:
        data = _read_owned_file(
            self.secret_path, forbidden_mode=_SECRET_FORBIDDEN_MODE, limit=MAX_SECRET_BYTES
        )
        try:
            text = data.decode("utf-8").removesuffix("\n")
        except UnicodeDecodeError:
            raise CommandError(f"{quote_untrusted_path(self.secret_path)} is not UTF-8") from None
        if not text or "\n" in text:
            raise CommandError(f"{quote_untrusted_path(self.secret_path)} must hold 1 line")
        return text


@dataclass(frozen=True, kw_only=True)
class WorkspaceGrant:
    name: str
    path: Path
    flavor: Flavor
    upstreams: Mapping[str, Upstream] = field(default_factory=dict)
    callback_origins: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "upstreams", MappingProxyType(dict(self.upstreams)))

    def select_upstreams(self, requested: Sequence[str]) -> tuple[Upstream, ...]:
        denied = [name for name in requested if name not in self.upstreams]
        if denied:
            raise CommandError(
                f"{TRUST_FILE_NAME} does not grant workspace {self.name} the upstreams: "
                + ", ".join(repr(name) for name in denied)
            )
        return tuple(self.upstreams[name] for name in requested)


# The number of symbolic links that Linux follows at most in the resolution
# of a path (path_resolution(7)).
_MAX_FOLLOWED_LINKS = 40
# The errors of readlink(2) for an entry that is not a symbolic link (EINVAL)
# and for an entry that is missing (ENOENT, and ENOTDIR when a file is in the
# place of its directory).
_ERRNOS_OF_NO_LINK = frozenset({errno.EINVAL, errno.ENOENT, errno.ENOTDIR})


@dataclass(frozen=True, kw_only=True)
class _Resolution:
    real_path: Path
    read_directories: tuple[Path, ...]


def _resolve(path: Path) -> _Resolution:
    """Returns the real path of `path` and each directory that the resolution reads.

    Path.resolve does not return these directories. A program that can
    write one of them can change the real path. The resolution follows the
    steps of path_resolution(7), but it keeps a missing entry as a name, as
    Path.resolve does.

    Raises CommandError when `path` is not absolute, when an entry cannot
    be read, or when the resolution follows more symbolic links than Linux
    does.
    """
    if not path.is_absolute():
        raise CommandError(f"{quote_untrusted_path(path)} must be an absolute path")
    pending_names = list(reversed(path.parts[1:]))
    real_path = Path(path.anchor)
    read_directories = []
    followed_link_count = 0
    while pending_names:
        name = pending_names.pop()
        if name == "..":
            real_path = real_path.parent
            continue
        read_directories.append(real_path)
        entry = real_path / name
        try:
            target = Path(os.readlink(entry))
        except OSError as readlink_error:
            if readlink_error.errno not in _ERRNOS_OF_NO_LINK:
                raise CommandError(
                    f"cannot read {quote_untrusted_path(entry)}: {readlink_error.strerror}"
                ) from None
            real_path = entry
            continue
        followed_link_count += 1
        if followed_link_count > _MAX_FOLLOWED_LINKS:
            raise CommandError(
                f"{quote_untrusted_path(path)} leads through more than"
                f" {_MAX_FOLLOWED_LINKS} symbolic links"
            )
        if target.is_absolute():
            real_path = Path(target.anchor)
            pending_names.extend(reversed(target.parts[1:]))
        else:
            pending_names.extend(reversed(target.parts))
    return _Resolution(real_path=real_path, read_directories=tuple(read_directories))


@dataclass(frozen=True, kw_only=True)
class Trust:
    global_scoped_feature_registry: GlobalScopedFeatureRegistry
    workspaces: Mapping[str, WorkspaceGrant] = field(default_factory=dict)
    builder_apparmor_profile_name: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspaces", MappingProxyType(dict(self.workspaces)))

    def find_grant(self, directory: str) -> WorkspaceGrant:
        real = os.path.realpath(directory)
        if not os.path.isdir(real):
            raise CommandError(f"{quote_untrusted_path(directory)} is not a directory")
        for grant in self.workspaces.values():
            if os.fspath(grant.path) == real:
                return grant
        # A registered path whose real path matches must contain a symbolic
        # link. The check runs here and not in the parser, so the mistake
        # stops only the workspace that has it.
        for grant in self.workspaces.values():
            if os.path.realpath(grant.path) == real:
                raise CommandError(
                    f"path of workspace {grant.name} in {TRUST_FILE_NAME} must not contain "
                    f"a symbolic link. Register {quote_untrusted_path(real)} instead."
                )
        raise CommandError(
            f"{quote_untrusted_path(real)} is not the path of a workspace in {TRUST_FILE_NAME}"
        )

    def check_that_each_workspace_is_apart_from(self, path: Path) -> None:
        """Raises CommandError when a program in a box can change what `path` leads to.

        That is the case when the directory of a workspace overlaps the
        real path of `path`. The directory overlaps the real path when the
        directory is the real path, holds the real path or is inside the
        real path. That is also the case when the resolution of `path`
        reads an entry of the directory of a workspace, because a program
        in the box can replace the entry with a symbolic link.
        """
        resolution = _resolve(path)
        for grant in self.workspaces.values():
            workspace_directory = grant.path.resolve()
            if workspace_directory == resolution.real_path:
                relation = "is"
            elif resolution.real_path.is_relative_to(workspace_directory):
                relation = "holds"
            elif workspace_directory.is_relative_to(resolution.real_path):
                relation = "is inside"
            else:
                relation = None
            if relation is not None:
                raise CommandError(
                    f"the directory of workspace {grant.name} {relation}"
                    f" {quote_untrusted_path(resolution.real_path)}, and a program in the box"
                    " can write each file of the directory of the workspace"
                )
            for directory in resolution.read_directories:
                if directory.is_relative_to(workspace_directory):
                    raise CommandError(
                        f"{quote_untrusted_path(path)} leads through"
                        f" {quote_untrusted_path(directory)} in the directory of workspace"
                        f" {grant.name}, and a program in the box can change what the path"
                        " leads to"
                    )


def _named_entries(*, context: str, value: object) -> list[tuple[str, object]]:
    if value is None:
        return []
    if not isinstance(value, dict):
        raise CommandError(f"{context} must be a mapping")
    return [(check_entry_name(name, context=context), item) for name, item in value.items()]


def _parse_origin(value: object, *, context: str) -> str:
    # A callback carries a code that grants access, so only a page that is
    # served over https may send it.
    origin = extract_https_origin(value) if isinstance(value, str) else None
    # Only the form that extract_https_origin returns is accepted, so 2
    # origins that are the same are also the same text.
    if origin is None or value != origin:
        raise CommandError(
            f"{context} must be an https origin such as 'https://example.com', in lowercase"
            " and without a path, a '/' at the end or the port 443"
        )
    return origin


def _parse_callback_site(value: object, *, name: str) -> frozenset[str]:
    context = f"callback_site {name}"
    if not isinstance(value, list):
        raise CommandError(f"{context} must be a list of origins")
    return frozenset(_parse_origin(item, context=f"origin of {context}") for item in value)


def _parse_upstream_type(value: dict, *, context: str) -> UpstreamType:
    has_header = "header" in value
    match value["type"]:
        case BearerType.type_name | CncfDistributionType.type_name if has_header:
            raise CommandError(f"header of {context} is allowed only with the type custom")
        case BearerType.type_name:
            return BearerType()
        case CncfDistributionType.type_name:
            return CncfDistributionType()
        case CustomType.type_name:
            if not has_header:
                raise CommandError(f"{context} has the type custom, so it must have the key header")
            header = value["header"]
            if not isinstance(header, str):
                raise CommandError(f"header of {context} must be a string")
            return CustomType(header)
        case _:
            names = ", ".join(upstream_type.type_name for upstream_type in get_args(UpstreamType))
            raise CommandError(f"type of {context} must be one of: {names}")


def _parse_read_only(value: dict, *, context: str) -> bool:
    # A key with the value null is rejected and does not give false,
    # because the key restricts the upstream.
    if "read_only" not in value:
        return False
    read_only = value["read_only"]
    if not isinstance(read_only, bool):
        raise CommandError(f"read_only of {context} must be true or false")
    return read_only


def _parse_upstream_url(value: object, *, context: str) -> UpstreamUrl:
    if not isinstance(value, str):
        raise CommandError(f"url of {context} must be a string")
    try:
        return UpstreamUrl.parse(value)
    except ValueError:
        raise CommandError(f"url of {context} must have {_UPSTREAM_URL_RULE}") from None


def _parse_access(value: dict, *, context: str, upstream_type: UpstreamType) -> UpstreamAccess:
    if "access" in value:
        return parse_member(
            value["access"], context=f"access of {context}", enum_type=UpstreamAccess
        )
    elif isinstance(upstream_type, CncfDistributionType):
        # The type allows only intercept, so the key would only repeat it.
        return UpstreamAccess.INTERCEPT
    else:
        return UpstreamAccess.NAME


def _parse_upstream(value: object, *, name: str) -> Upstream:
    context = f"upstream {name}"
    check_keys(
        value,
        context=context,
        required={"type", "url", "secret"},
        optional={"header", "read_only", "access"},
    )
    upstream_type = _parse_upstream_type(value, context=context)
    return Upstream(
        name=name,
        type=upstream_type,
        url=_parse_upstream_url(value["url"], context=context),
        secret_path=parse_path(value["secret"], context=f"secret of {context}"),
        read_only=_parse_read_only(value, context=context),
        access=_parse_access(value, context=context, upstream_type=upstream_type),
    )


def _parse_granted_names(
    *, context: str, workspace: dict, key: str, defined: Mapping[str, object]
) -> list[str]:
    granted = workspace.get(key)
    if granted is None:
        return []
    list_context = f"{key} of {context}"
    if not isinstance(granted, list):
        raise CommandError(f"{list_context} must be a list")
    for index, granted_name in enumerate(granted):
        if not isinstance(granted_name, str) or granted_name not in defined:
            raise CommandError(f"{list_context} has an undefined name: {granted_name!r}")
        if granted_name in granted[:index]:
            raise CommandError(f"{list_context} has the name {granted_name!r} twice")
    return granted


@dataclass(frozen=True, kw_only=True)
class _GrantableEntries:
    upstreams: Mapping[str, Upstream]
    callback_sites: Mapping[str, frozenset[str]]
    flavors: Mapping[str, Flavor]

    def parse_upstreams(self, workspace: dict, *, context: str) -> dict[str, Upstream]:
        names = _parse_granted_names(
            context=context, workspace=workspace, key="upstreams", defined=self.upstreams
        )
        return {name: self.upstreams[name] for name in names}

    def parse_callback_origins(self, workspace: dict, *, context: str) -> frozenset[str]:
        names = _parse_granted_names(
            context=context, workspace=workspace, key="callback_sites", defined=self.callback_sites
        )
        return frozenset().union(*(self.callback_sites[name] for name in names))

    def resolve_flavor(self, workspace: dict, *, context: str) -> Flavor:
        name = workspace.get("flavor")
        if name is None:
            if DEFAULT_FLAVOR_NAME not in self.flavors:
                raise CommandError(
                    f"{context} names no flavor, so flavors must define {DEFAULT_FLAVOR_NAME}"
                )
            return self.flavors[DEFAULT_FLAVOR_NAME]
        if not isinstance(name, str) or name not in self.flavors:
            raise CommandError(f"{context} has an undefined flavor: {name!r}")
        return self.flavors[name]


def _parse_workspace(value: object, *, name: str, grantable: _GrantableEntries) -> WorkspaceGrant:
    context = f"workspace {name}"
    check_keys(
        value,
        context=context,
        required={"path"},
        optional={"upstreams", "callback_sites", "flavor"},
    )
    return WorkspaceGrant(
        name=name,
        path=parse_path(value["path"], context=f"path of {context}"),
        upstreams=grantable.parse_upstreams(value, context=context),
        callback_origins=grantable.parse_callback_origins(value, context=context),
        flavor=grantable.resolve_flavor(value, context=context),
    )


def _parse_builder_apparmor_profile_name(value: object) -> str | None:
    if value is None:
        return None
    builder = check_keys(value, context="builder", required=set(), optional={"apparmor"})
    profile = builder.get("apparmor")
    if profile is None:
        return None
    if not isinstance(profile, str) or not profile:
        raise CommandError("builder.apparmor must be the name of an AppArmor profile")
    return profile


def parse_trust(data: bytes, *, unscoped_feature_registry: UnscopedFeatureRegistry) -> Trust:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as decode_error:
        raise CommandError(f"{TRUST_FILE_NAME} is not UTF-8: {decode_error}") from None
    try:
        document = yaml.safe_load(text)
    except Exception as load_error:
        raise CommandError(f"{TRUST_FILE_NAME} is not valid YAML: {load_error}") from None
    if document is None:
        # An empty file still gives each feature the global scope without a
        # configuration.
        document = {}
    check_keys(
        document,
        context=TRUST_FILE_NAME,
        required=set(),
        optional={
            "builder",
            "configurations",
            "upstreams",
            "callback_sites",
            "flavors",
            "workspaces",
        },
    )

    configs = document.get("configurations")
    global_scoped_feature_registry = GlobalScopedFeatureRegistry(
        unscoped_feature_registry=unscoped_feature_registry,
        configs={} if configs is None else check_mapping(configs, context="configurations"),
        context="configurations",
    )
    flavors = {
        name: parse_flavor(
            value,
            name=name,
            global_scoped_feature_registry=global_scoped_feature_registry,
        )
        for name, value in _named_entries(context="flavors", value=document.get("flavors"))
    }
    grantable = _GrantableEntries(
        upstreams={
            name: _parse_upstream(value, name=name)
            for name, value in _named_entries(context="upstreams", value=document.get("upstreams"))
        },
        callback_sites={
            name: _parse_callback_site(value, name=name)
            for name, value in _named_entries(
                context="callback_sites", value=document.get("callback_sites")
            )
        },
        flavors=flavors,
    )
    workspaces = {
        name: _parse_workspace(value, name=name, grantable=grantable)
        for name, value in _named_entries(context="workspaces", value=document.get("workspaces"))
    }
    owners: dict[Path, str] = {}
    for grant in workspaces.values():
        if grant.path in owners:
            raise CommandError(
                f"workspaces {owners[grant.path]} and {grant.name} have the same path"
            )
        owners[grant.path] = grant.name
    # A program in the box of the outer workspace can write the parent of
    # the directory of the inner workspace. So it can replace that directory
    # with a symbolic link after `start` has checked the real path, and the
    # daemon of Docker then mounts the target of the link into the inner
    # box. Docker Engine 29.10.1 followed a symbolic link in the source of
    # a bind mount.
    for grant in workspaces.values():
        for parent in grant.path.parents:
            if parent in owners:
                raise CommandError(f"workspace {grant.name} is inside workspace {owners[parent]}")
    return Trust(
        global_scoped_feature_registry=global_scoped_feature_registry,
        workspaces=workspaces,
        builder_apparmor_profile_name=_parse_builder_apparmor_profile_name(document.get("builder")),
    )


def _find_paths_that_the_tools_rely_on(trust: Trust) -> list[Path]:
    paths = [
        hosttools_config_dir(),
        trust_path(),
        hosttools_state_dir(),
        hosttools_data_dir(),
        HOSTTOOLS_ROOT,
    ]
    runtime_dir = hosttools_runtime_dir()
    if runtime_dir is not None:
        paths.append(runtime_dir)
    for feature in trust.global_scoped_feature_registry.values():
        paths.extend(feature.paths_that_no_workspace_may_overlap())
    paths.extend(
        upstream.secret_path
        for grant in trust.workspaces.values()
        for upstream in grant.upstreams.values()
    )
    return paths


def load_trust(unscoped_feature_registry: UnscopedFeatureRegistry) -> Trust:
    data = _read_owned_file(
        trust_path(), forbidden_mode=_TRUST_FORBIDDEN_MODE, limit=MAX_TRUST_BYTES
    )
    trust = parse_trust(data, unscoped_feature_registry=unscoped_feature_registry)
    for path in _find_paths_that_the_tools_rely_on(trust):
        trust.check_that_each_workspace_is_apart_from(path)
    return trust
