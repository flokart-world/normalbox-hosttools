"""Selects the releases of the editor and of nginx for a run.

A run uses the newest release. The release stays fixed for the whole run,
so that a release made during the run does not change what the containers
use.
"""

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass

from .errors import CommandError

VSCODE_UPDATE_SERVICE = "https://update.code.visualstudio.com"
VSCODE_API = f"{VSCODE_UPDATE_SERVICE}/api"
# The platform of the server that `code serve-web` downloads.
VSCODE_SERVER_PLATFORM = "server-linux-x64-web"
# The Alpine build of the CLI of VS Code 1.148.0 is a static-pie executable,
# so it does not depend on the libc of the workspace image.
VSCODE_CLI_PLATFORM = "cli-alpine-x64"

NGINX_REPOSITORY = "nginx"
NGINX_TAG = "alpine"
NGINX_IMAGE = f"{NGINX_REPOSITORY}:{NGINX_TAG}"
DOCKER_HUB_NGINX_TAG_URL = (
    f"https://hub.docker.com/v2/repositories/library/{NGINX_REPOSITORY}/tags/{NGINX_TAG}"
)

_REQUEST_TIMEOUT_IN_SECONDS = 30
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_DIGEST_RE = re.compile(rf"sha256:{_SHA256_RE.pattern}")


def _fetch_json(url: str) -> object:
    try:
        with urllib.request.urlopen(url, timeout=_REQUEST_TIMEOUT_IN_SECONDS) as response:
            return json.load(response)
    except (urllib.error.URLError, OSError, ValueError) as fetch_error:
        raise CommandError(f"cannot read {url}: {fetch_error}") from None


@dataclass(frozen=True)
class EditorRelease:
    """A stable release of VS Code."""

    commit: str
    cli_sha256: str

    @property
    def cli_url(self) -> str:
        """Returns the URL from which the CLI of the release is downloaded."""
        return f"{VSCODE_UPDATE_SERVICE}/commit:{self.commit}/{VSCODE_CLI_PLATFORM}/stable"


def _fetch_cli_sha256(commit: str) -> str:
    # The download URL redirects to a CDN, so the hash from the update
    # service is what binds the downloaded file to the release.
    version = _fetch_json(f"{VSCODE_API}/versions/commit:{commit}/{VSCODE_CLI_PLATFORM}/stable")
    if not isinstance(version, dict) or version.get("version") != commit:
        raise CommandError(f"the update service of VS Code gave no CLI for commit {commit}")
    sha256 = version.get("sha256hash")
    if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
        raise CommandError(
            f"the update service of VS Code gave no valid hash of the CLI for commit {commit}"
        )
    return sha256


def _fetch_newest_commit() -> str:
    # The commit comes from the platform of the server, because serve-web
    # must find the server of the commit.
    release = _fetch_json(f"{VSCODE_API}/update/{VSCODE_SERVER_PLATFORM}/stable/latest")
    commit = release.get("version") if isinstance(release, dict) else None
    if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
        raise CommandError(
            "the update service of VS Code gave no valid commit of the newest release"
        )
    return commit


def select_editor_release() -> EditorRelease:
    """Returns the newest stable release of the editor.

    The release names the CLI of the same commit, because the CLI and the
    server must use the same commit. Reads the update service and writes no
    file.

    Raises CommandError when the update service cannot be read or answers in
    an unknown form.
    """
    commit = _fetch_newest_commit()
    return EditorRelease(commit=commit, cli_sha256=_fetch_cli_sha256(commit))


def select_nginx_image() -> str:
    """Returns the current image of the tag of nginx, with its digest.

    Raises CommandError when Docker Hub cannot be read or answers in an
    unknown form.
    """
    tag = _fetch_json(DOCKER_HUB_NGINX_TAG_URL)
    digest = tag.get("digest") if isinstance(tag, dict) else None
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise CommandError(f"Docker Hub gave no valid digest for {NGINX_IMAGE}")
    return f"{NGINX_IMAGE}@{digest}"
