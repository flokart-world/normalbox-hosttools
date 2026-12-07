"""Gives the results that a fake of subprocess.run returns."""

import subprocess


def completed(*, returncode=0, stdout="", stderr=""):
    """Returns the result of a command that has ended with `returncode`."""
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)
