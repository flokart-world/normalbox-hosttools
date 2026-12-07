import re

from ...parsing import parse_matching_strings

_EXTENSION_ID_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9-]*\.[A-Za-z0-9][A-Za-z0-9-]*(@[0-9][0-9A-Za-z.+-]*)?"
)


def parse_extension_ids(value: object, *, context: str) -> tuple[str, ...]:
    """Returns the IDs of VS Code extensions in the list `value`.

    Raises CommandError unless `value` is a list of IDs of the form
    publisher.name[@version], without a duplicate.
    """
    return parse_matching_strings(
        value, context=context, pattern=_EXTENSION_ID_RE, rule="the form publisher.name[@version]"
    )
