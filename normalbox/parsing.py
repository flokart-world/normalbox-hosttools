"""Parses the values of loaded data, such as a document that yaml.safe_load returns.

The functions check values of the types that a loader of YAML or JSON
returns, so they do not depend on the format of the file.
"""

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol, TypeVar

from .errors import CommandError

_MemberT = TypeVar("_MemberT", bound=Enum)
_ValueT = TypeVar("_ValueT")
_ParsedT = TypeVar("_ParsedT", covariant=True)


class Parser(Protocol[_ParsedT]):
    """A function that parses `value`, and states the place `context` in its errors."""

    def __call__(self, value: object, /, *, context: str) -> _ParsedT: ...


def entry_context(*, context: str, key: str) -> str:
    """Returns the context of the entry `key` in the mapping at the place `context`."""
    return f"{context}.{key}"


def check_mapping(value: object, *, context: str) -> dict:
    """Returns `value`, or raises CommandError when it is not a mapping."""
    if not isinstance(value, dict):
        raise CommandError(f"{context} must be a mapping")
    return value


def _check_no_other_keys(value: dict, *, context: str, allowed: set[str]) -> None:
    unknown = sorted(repr(key) for key in value if key not in allowed)
    if unknown:
        raise CommandError(f"{context} has unknown keys: {', '.join(unknown)}")


def _missing_keys_error(*, context: str, missing: Iterable[str]) -> CommandError:
    return CommandError(f"{context} must have the keys: {', '.join(sorted(missing))}")


@dataclass(frozen=True, kw_only=True)
class MissingKey:
    """The record that the mapping at the place `context` lacks the required key `key`.

    A parse can give it in place of the value of the key. require raises the
    error for it.
    """

    context: str
    key: str


def require(value: _ValueT | MissingKey) -> _ValueT:
    """Returns `value`, or raises CommandError when `value` is a MissingKey.

    The error states that the mapping must have the key.
    """
    if isinstance(value, MissingKey):
        raise _missing_keys_error(context=value.context, missing=[value.key])
    return value


def check_keys(value: object, *, context: str, required: set[str], optional: set[str]) -> dict:
    """Returns `value`, or raises CommandError unless it is a mapping with the allowed keys.

    The mapping must have every key in `required`, and no key outside
    `required` and `optional`.
    """
    mapping = check_mapping(value, context=context)
    _check_no_other_keys(mapping, context=context, allowed=required | optional)
    missing = required - mapping.keys()
    if missing:
        raise _missing_keys_error(context=context, missing=missing)
    return mapping


def parse_member(value: object, *, context: str, enum_type: type[_MemberT]) -> _MemberT:
    """Returns the member of `enum_type` whose value is `value`.

    Raises CommandError when no member has the value.
    """
    try:
        return enum_type(value)
    except ValueError:
        values_text = ", ".join(sorted(member.value for member in enum_type))
        raise CommandError(f"{context} must be one of: {values_text}") from None


def parse_path(value: object, *, context: str) -> Path:
    """Returns the absolute path that the string `value` gives.

    A leading `~` is expanded to the home of the current user. Raises
    CommandError unless the path is absolute and has no '.', '..', '//' or
    '/' at the end.
    """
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


def parse_unique_strings(value: object, *, context: str) -> tuple[str, ...]:
    """Returns the strings of the list `value`.

    Raises CommandError unless `value` is a list of strings without a
    duplicate.
    """
    if not isinstance(value, list):
        raise CommandError(f"{context} must be a list")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise CommandError(f"{context} has an item of type {type(item).__name__}")
        if item in result:
            raise CommandError(f"{context} has {item!r} twice")
        result.append(item)
    return tuple(result)


def parse_matching_strings(
    value: object, *, context: str, pattern: re.Pattern[str], rule: str
) -> tuple[str, ...]:
    """Returns the strings of the list `value`.

    Raises CommandError unless `value` is a list of strings that match
    `pattern`, without a duplicate. The error states `rule`.
    """
    items = parse_unique_strings(value, context=context)
    for item in items:
        if not pattern.fullmatch(item):
            raise CommandError(
                f"{context} has an invalid item: {item!r}. An item must have {rule}."
            )
    return items


class MappingReader:
    """Reads the entries of a mapping, and rejects the entries that are not read.

    The reader is a context manager. When the block ends without an
    exception, the reader raises CommandError for the keys that the block
    did not read, so the keys that the block reads are the only keys that the
    mapping may have.
    """

    def __init__(self, *, context: str, value: object) -> None:
        """Raises CommandError unless `value` is a mapping."""
        self._context = context
        self._value = check_mapping(value, context=context)
        self._read_keys: set[str] = set()

    def __enter__(self) -> "MappingReader":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        if exc_type is not None:
            return
        _check_no_other_keys(self._value, context=self._context, allowed=self._read_keys)

    def required_on_use(self, *, key: str, parse: Parser[_ValueT]) -> _ValueT | MissingKey:
        """Returns the value of `key` that `parse` returns.

        Returns a MissingKey for `key` when the key is missing.
        """
        self._read_keys.add(key)
        if key not in self._value:
            return MissingKey(context=self._context, key=key)
        return parse(self._value[key], context=entry_context(context=self._context, key=key))

    def required(self, *, key: str, parse: Parser[_ValueT]) -> _ValueT:
        """Returns the value of `key` that `parse` returns.

        Raises CommandError when the key is missing.
        """
        return require(self.required_on_use(key=key, parse=parse))

    def optional(self, *, key: str, parse: Parser[_ValueT], default: _ValueT) -> _ValueT:
        """Returns the value of `key` that `parse` returns.

        Returns `default` when the key is missing or null.
        """
        self._read_keys.add(key)
        item = self._value.get(key)
        return (
            default
            if item is None
            else parse(item, context=entry_context(context=self._context, key=key))
        )
