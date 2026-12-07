"""Reads and validates `.normalbox/config.yaml` of a workspace.

An attacker in the box can write this file, so it is untrusted input. The
reader accepts only the keys and value forms that this module defines. The
file states what the workspace requests. It grants nothing, because only
the host decides what a workspace gets.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from enum import Enum
from types import MappingProxyType

import yaml

from .entry_names import ENTRY_NAME_RE, ENTRY_NAME_RULE
from .errors import CommandError
from .feature_selection import parse_unchecked_feature_names
from .parsing import check_keys, parse_matching_strings, parse_member

GUEST_CONFIG_FILE_NAME = "config.yaml"
MAX_GUEST_CONFIG_BYTES = 64 * 1024

_USER_RE = re.compile(r"[a-z_][a-z0-9_-]*")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class GeneratedSource(Enum):
    """A value that the host tools generate for each run."""

    PROXY_TOKEN = "proxy_token"


def _parse_user(value: object) -> str:
    if not isinstance(value, str) or not _USER_RE.fullmatch(value):
        raise CommandError("user must be a user name of lowercase letters, digits, '_' and '-'")
    return value


def _parse_env_value(item: object, *, name: str) -> str | GeneratedSource:
    if isinstance(item, dict):
        # A generated value is a mapping, so that every string stays a
        # literal value and needs no escape.
        if set(item) != {"from"}:
            raise CommandError(f"env {name} must be a string or a mapping with only 'from'")
        return parse_member(
            item["from"], context=f"'from' of env {name}", enum_type=GeneratedSource
        )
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
        env[name] = _parse_env_value(item, name=name)
    return env


def _parse_upstreams(value: object) -> tuple[str, ...]:
    return parse_matching_strings(
        value, context="upstreams", pattern=ENTRY_NAME_RE, rule=ENTRY_NAME_RULE
    )


def _parse_features(value: object) -> frozenset[str]:
    return parse_unchecked_feature_names(value, context="features")


@dataclass(frozen=True, kw_only=True)
class GuestConfig:
    """The settings that the guest writes in `.normalbox/config.yaml` of a workspace."""

    user: str = field(default="vscode", metadata={"parser": _parse_user})
    env: Mapping[str, str | GeneratedSource] = field(
        default_factory=dict, metadata={"parser": _parse_env}
    )
    features: frozenset[str] = field(default=frozenset(), metadata={"parser": _parse_features})
    upstreams: tuple[str, ...] = field(default=(), metadata={"parser": _parse_upstreams})

    def __post_init__(self) -> None:
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))


_PARSERS = {
    config_field.name: config_field.metadata["parser"] for config_field in fields(GuestConfig)
}


def _check_proxy_token(config: GuestConfig) -> None:
    uses_token = any(item is GeneratedSource.PROXY_TOKEN for item in config.env.values())
    # Without an upstream, no proxy runs, so there is no token to give.
    if uses_token and not config.upstreams:
        raise CommandError(
            f"env takes 'from: {GeneratedSource.PROXY_TOKEN.value}', but upstreams is empty"
        )


def parse_guest_config(data: bytes) -> GuestConfig:
    """Returns the configuration that `data` describes.

    A key that is missing or set to null takes the default of GuestConfig. The
    names in `features` are not checked against a registry.

    Raises CommandError when the data is not a valid configuration.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as decode_error:
        raise CommandError(f"{GUEST_CONFIG_FILE_NAME} is not UTF-8: {decode_error}") from None
    try:
        document = yaml.safe_load(text)
    except Exception as load_error:
        raise CommandError(f"{GUEST_CONFIG_FILE_NAME} is not valid YAML: {load_error}") from None

    if document is None:
        return GuestConfig()
    check_keys(document, context=GUEST_CONFIG_FILE_NAME, required=set(), optional=set(_PARSERS))

    values = {key: _PARSERS[key](value) for key, value in document.items() if value is not None}
    config = GuestConfig(**values)
    _check_proxy_token(config)
    return config
