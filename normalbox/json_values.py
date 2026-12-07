"""Checks the values that are to be written as JSON."""

import math
from collections.abc import Mapping

from .errors import CommandError
from .parsing import check_mapping


def parse_json_object(value: object, *, context: str) -> Mapping[str, object]:
    """Returns the mapping `value`.

    Raises CommandError unless `value` is a mapping that can be written as
    JSON without a change. The error names the place of the value from
    `context`.
    """
    check_mapping(value, context=context)
    # An exit entry ends the ancestry of its container, so a container that
    # 2 keys share through an alias passes, and only a container inside
    # itself is rejected.
    ancestor_ids: set[int] = set()
    stack: list[tuple[str, object, bool]] = [(context, value, False)]
    while stack:
        item_context, item, is_exit = stack.pop()
        if is_exit:
            ancestor_ids.remove(id(item))
            continue
        if item is None or isinstance(item, bool | int | str):
            continue
        if isinstance(item, float):
            if not math.isfinite(item):
                raise CommandError(f"{item_context} has the number {item}, which JSON cannot hold")
            continue
        if isinstance(item, list):
            children = [(f"{item_context}[{index}]", child) for index, child in enumerate(item)]
        elif isinstance(item, dict):
            for key in item:
                if not isinstance(key, str):
                    raise CommandError(f"{item_context} has a key of type {type(key).__name__}")
            children = [(f"{item_context}[{key!r}]", child) for key, child in item.items()]
        else:
            raise CommandError(
                f"{item_context} has a value of type {type(item).__name__}, which JSON cannot hold"
            )
        if id(item) in ancestor_ids:
            raise CommandError(f"{item_context} contains itself, which JSON cannot hold")
        ancestor_ids.add(id(item))
        stack.append((item_context, item, True))
        # The items go on the stack in reverse, so that the first error in the
        # order of the file is reported.
        stack.extend((child_context, child, False) for child_context, child in reversed(children))
    return value
