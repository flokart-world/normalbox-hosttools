"""Holds the minimum age of the releases that a run uses."""

from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True)
class Cooldown:
    """How old a release must be before a run uses it.

    A release that is younger than this can still be withdrawn when it is
    found to be malicious.
    """

    vscode: timedelta = timedelta(days=3)
    nginx: timedelta = timedelta(days=7)
