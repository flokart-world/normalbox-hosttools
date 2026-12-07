"""Builds the YAML documents of the tests from Python values.

A case writes YAML text, and not a Python value, when it checks one of the
following:
- A value that JSON cannot hold, such as an alias, a tag, a date, nan, inf or a
  key that is not a string.
- The notation of a value, such as an unquoted scalar.
- Text that is not a valid YAML document.
PyYAML writes the text of a case that is built from a Python value, so such a
case cannot determine the text that the project receives.
"""

import yaml


def yaml_document(value: object) -> bytes:
    """Returns `value` as a YAML document that keeps the order of the keys."""
    return yaml.safe_dump(value, sort_keys=False).encode()
