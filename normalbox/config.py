"""Reads and validates `.normalbox/config.yaml` of a workspace.

An AI in the workspace can write this file, so it is untrusted input. The
reader accepts only the keys and value forms that this module defines. The
file states what the workspace requests. It grants nothing, because only
the host decides what a workspace gets.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from enum import Enum
from types import MappingProxyType
from typing import TypeVar

import yaml

from .errors import CommandError

CONFIG_FILE_NAME = "config.yaml"
MAX_CONFIG_BYTES = 64 * 1024

_USER_RE = re.compile(r"[a-z_][a-z0-9_-]*")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_EXTENSION_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9-]*\.[A-Za-z0-9][A-Za-z0-9-]*(@[0-9][0-9A-Za-z.+-]*)?"
)
# An upstream name becomes a host name in the network of the workspace.
_UPSTREAM_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


class Feature(Enum):
    DIND = "dind"


class GeneratedSource(Enum):
    """A value that the host tools generate for each run."""

    PROXY_TOKEN = "proxy_token"


_MemberT = TypeVar("_MemberT", bound=Enum)


def _parse_member(enum_type: type[_MemberT], value: object, context: str) -> _MemberT:
    try:
        return enum_type(value)
    except ValueError:
        values_text = ", ".join(sorted(member.value for member in enum_type))
        raise CommandError(f"{context} must be one of: {values_text}") from None


def _parse_user(value: object) -> str:
    if not isinstance(value, str) or not _USER_RE.fullmatch(value):
        raise CommandError("user must be a user name of lowercase letters, digits, '_' and '-'")
    return value


def _parse_env_value(name: str, item: object) -> str | GeneratedSource:
    if isinstance(item, dict):
        # A generated value is a mapping, so that every string stays a
        # literal value and needs no escape.
        if set(item) != {"from"}:
            raise CommandError(f"env {name} must be a string or a mapping with only 'from'")
        return _parse_member(GeneratedSource, item["from"], f"'from' of env {name}")
    # Converting a number or a boolean to a string would hide a typing
    # mistake, so the value must be quoted.
    if not isinstance(item, str):
        raise CommandError(f"env {name} must be a quoted string or a mapping with 'from'")
    if "\0" in item or "\n" in item:
        raise CommandError(f"env {name} must not contain NUL or a newline")
    return item


def _parse_env(value: object) -> Mapping[str, str | GeneratedSource]:
    if not isinstance(value, dict):
        raise CommandError("env must be a mapping of names to values")
    env: dict[str, str | GeneratedSource] = {}
    for name, item in value.items():
        if not isinstance(name, str):
            raise CommandError(f"env has a name of type {type(name).__name__}")
        if not _ENV_NAME_RE.fullmatch(name):
            raise CommandError(f"env has an invalid name: {name!r}")
        env[name] = _parse_env_value(name, item)
    return env


def _parse_unique_strings(key: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise CommandError(f"{key} must be a list")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise CommandError(f"{key} has an item of type {type(item).__name__}")
        if item in result:
            raise CommandError(f"{key} has {item!r} twice")
        result.append(item)
    return tuple(result)


def _parse_matching_strings(key: str, value: object, pattern: re.Pattern[str]) -> tuple[str, ...]:
    items = _parse_unique_strings(key, value)
    for item in items:
        if not pattern.fullmatch(item):
            raise CommandError(f"{key} has an invalid item: {item!r}")
    return items


def _parse_extensions(value: object) -> tuple[str, ...]:
    return _parse_matching_strings("extensions", value, _EXTENSION_RE)


def _parse_upstreams(value: object) -> tuple[str, ...]:
    return _parse_matching_strings("upstreams", value, _UPSTREAM_RE)


def _parse_features(value: object) -> frozenset[Feature]:
    names = _parse_unique_strings("features", value)
    return frozenset(_parse_member(Feature, name, f"feature {name!r}") for name in names)


@dataclass(frozen=True)
class Config:
    user: str = field(default="vscode", metadata={"parser": _parse_user})
    env: Mapping[str, str | GeneratedSource] = field(
        default_factory=dict, metadata={"parser": _parse_env}
    )
    extensions: tuple[str, ...] = field(default=(), metadata={"parser": _parse_extensions})
    features: frozenset[Feature] = field(default=frozenset(), metadata={"parser": _parse_features})
    upstreams: tuple[str, ...] = field(default=(), metadata={"parser": _parse_upstreams})

    def __post_init__(self) -> None:
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))


_PARSERS = {config_field.name: config_field.metadata["parser"] for config_field in fields(Config)}


def _check_proxy_token(config: Config) -> None:
    uses_token = any(item is GeneratedSource.PROXY_TOKEN for item in config.env.values())
    # Without an upstream, no proxy runs, so there is no token to give.
    if uses_token and not config.upstreams:
        raise CommandError(
            f"env takes 'from: {GeneratedSource.PROXY_TOKEN.value}', but upstreams is empty"
        )


def parse_config(data: bytes) -> Config:
    """Returns the configuration that `data` describes.

    A key that is missing or set to null takes the default of Config.

    Raises CommandError when the data is not a valid configuration.
    """
    if len(data) > MAX_CONFIG_BYTES:
        raise CommandError(f"{CONFIG_FILE_NAME} is larger than {MAX_CONFIG_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as decode_error:
        raise CommandError(f"{CONFIG_FILE_NAME} is not UTF-8: {decode_error}") from None
    try:
        document = yaml.safe_load(text)
    except Exception as load_error:
        raise CommandError(f"{CONFIG_FILE_NAME} is not valid YAML: {load_error}") from None

    if document is None:
        return Config()
    if not isinstance(document, dict):
        raise CommandError(f"{CONFIG_FILE_NAME} must be a mapping")
    unknown = sorted(repr(key) for key in document if key not in _PARSERS)
    if unknown:
        raise CommandError(f"{CONFIG_FILE_NAME} has unknown keys: {', '.join(unknown)}")

    values = {key: _PARSERS[key](value) for key, value in document.items() if value is not None}
    config = Config(**values)
    _check_proxy_token(config)
    return config
