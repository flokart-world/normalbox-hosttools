"""Selects the releases of the editor and of the proxy for a run.

A run uses the newest release that is older than the cooldown of
`trust.yaml`. For nginx, the releases are the images that runs saw. A
release stays fixed for the whole run, so that a release made during the
run does not change what the containers use. A cooldown of 0 selects the
newest release.
"""

import fcntl
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from operator import attrgetter
from pathlib import Path

from .errors import CommandError
from .files import write_atomically
from .trust import TRUST_FILE_NAME

VSCODE_UPDATE_SERVICE = "https://update.code.visualstudio.com"
VSCODE_API = f"{VSCODE_UPDATE_SERVICE}/api"
# The platform of the server that `code serve-web` downloads.
VSCODE_SERVER_PLATFORM = "server-linux-x64-web"
# The Alpine build of the CLI of VS Code 1.148.0 is a static-pie executable,
# so it does not depend on the libc of the workspace image.
VSCODE_CLI_PLATFORM = "cli-alpine-x64"
# Each commit costs 1 request for its release time. On 2026-11-29, the 10
# newest stable commits spanned 33 days.
MAX_VSCODE_COMMITS = 10
# The update service gives the release time in milliseconds since the epoch.
_MILLISECONDS_PER_SECOND = 1000

NGINX_REPOSITORY = "nginx"
NGINX_TAG = "alpine"
NGINX_IMAGE = f"{NGINX_REPOSITORY}:{NGINX_TAG}"
DOCKER_HUB_NGINX_TAG_URL = (
    f"https://hub.docker.com/v2/repositories/library/{NGINX_REPOSITORY}/tags/{NGINX_TAG}"
)
NGINX_HISTORY_FILE_NAME = "nginx-images.json"
_HISTORY_FILE_MODE = 0o644
# Bounds the size of the history. The history holds only the images that
# runs saw, so the age of the oldest kept image depends on how often runs
# start.
MAX_SEEN_IMAGES = 10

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


def _cooldown_hint(key: str) -> str:
    return f"Set cooldown.{key} in {TRUST_FILE_NAME} to 0 to use the newest release."


def _newest_commit_older_than(cooldown: timedelta, now: datetime) -> str:
    commits = _fetch_json(f"{VSCODE_API}/commits/stable/{VSCODE_SERVER_PLATFORM}")
    if not isinstance(commits, list):
        raise CommandError("the update service of VS Code gave no list of commits")
    # The search stops at the first commit that is old enough, so it relies
    # on the list being newest first, and checks that order while it iterates.
    previous_released_at = None
    for commit in commits[:MAX_VSCODE_COMMITS]:
        if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
            raise CommandError("the update service of VS Code gave an invalid commit")
        version = _fetch_json(
            f"{VSCODE_API}/versions/commit:{commit}/{VSCODE_SERVER_PLATFORM}/stable"
        )
        released_at_in_ms = version.get("timestamp") if isinstance(version, dict) else None
        if type(released_at_in_ms) is not int:
            raise CommandError(f"the update service of VS Code gave no time for commit {commit}")
        released_at = datetime.fromtimestamp(released_at_in_ms / _MILLISECONDS_PER_SECOND, UTC)
        if previous_released_at is not None and released_at > previous_released_at:
            raise CommandError("the update service of VS Code gave the commits out of order")
        if now - released_at >= cooldown:
            return commit
        previous_released_at = released_at
    raise CommandError(
        f"none of the {MAX_VSCODE_COMMITS} newest releases of VS Code is older than "
        f"{cooldown.days} days. {_cooldown_hint('vscode')}"
    )


@dataclass(frozen=True)
class SeenImage:
    """An image of the tag of nginx that a run saw on Docker Hub."""

    digest: str
    pushed_at: datetime


def _parse_push_time(value: object) -> datetime | None:
    try:
        pushed_at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return pushed_at if pushed_at is not None and pushed_at.tzinfo is not None else None


def _parse_seen_image(item: object) -> SeenImage | None:
    digest = item.get("digest") if isinstance(item, dict) else None
    pushed_at = _parse_push_time(item.get("pushed_at")) if isinstance(item, dict) else None
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest) or pushed_at is None:
        return None
    return SeenImage(digest=digest, pushed_at=pushed_at)


def _read_seen_images(history_path: Path) -> list[SeenImage]:
    try:
        items = json.loads(history_path.read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as read_error:
        raise CommandError(f"cannot read {history_path}: {read_error}") from None
    invalid = CommandError(f"{history_path} holds no valid history of images. Remove the file.")
    if not isinstance(items, list):
        raise invalid
    images = [_parse_seen_image(item) for item in items]
    if None in images:
        raise invalid
    return images


def _merge_seen_images(images: list[SeenImage]) -> tuple[SeenImage, ...]:
    """Returns the newest MAX_SEEN_IMAGES of `images`, newest first, with 1 entry for each digest.

    An earlier entry in `images` wins over a later one with the same digest.
    """
    unique_images = list({image.digest: image for image in reversed(images)}.values())
    newest_images = sorted(unique_images, key=attrgetter("pushed_at"), reverse=True)
    return tuple(newest_images[:MAX_SEEN_IMAGES])


@dataclass(frozen=True)
class ImageHistory:
    """The history of the images of the tag of nginx that runs saw.

    The file at `path` is shared by every workspace. Its directory must exist.
    """

    path: Path

    def add(self, seen_image: SeenImage) -> tuple[SeenImage, ...]:
        """Adds `seen_image`, and returns the images that the history keeps, newest first.

        The file is read under a lock, so that the images that other runs add
        at the same time are kept.

        Raises CommandError when the file cannot be read or written.
        """
        lock_path = self.path.with_name(self.path.name + ".lock")
        try:
            with open(lock_path, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                kept_images = _merge_seen_images([seen_image, *_read_seen_images(self.path)])
                text = json.dumps(
                    [
                        {"digest": kept.digest, "pushed_at": kept.pushed_at.isoformat()}
                        for kept in kept_images
                    ]
                )
                write_atomically(self.path, text, mode=_HISTORY_FILE_MODE)
        except OSError as write_error:
            raise CommandError(f"cannot write {self.path}: {write_error}") from None
        return kept_images


def _newest_old_enough(
    images: tuple[SeenImage, ...], cooldown: timedelta, now: datetime
) -> SeenImage | None:
    old_enough = [image for image in images if now - image.pushed_at >= cooldown]
    return max(old_enough, key=attrgetter("pushed_at"), default=None)


def _fetch_current_nginx_image() -> SeenImage:
    """Returns the current image of the tag, with the time of its push.

    On 2026-11-29, the tag endpoint of the Hub API v2 gave the digest and
    `tag_last_pushed` of the current image only, and every versioned alpine
    tag of the supported versions was pushed again at the same time as
    `alpine`. So Docker Hub gives no earlier image of a supported version.

    Raises CommandError when Docker Hub cannot be read or answers in an
    unknown form.
    """
    tag = _fetch_json(DOCKER_HUB_NGINX_TAG_URL)
    digest = tag.get("digest") if isinstance(tag, dict) else None
    pushed_at = _parse_push_time(tag.get("tag_last_pushed")) if isinstance(tag, dict) else None
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise CommandError(f"Docker Hub gave no valid digest for {NGINX_IMAGE}")
    if pushed_at is None:
        raise CommandError(f"Docker Hub gave no valid push time for {NGINX_IMAGE}")
    return SeenImage(digest=digest, pushed_at=pushed_at)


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


@dataclass(frozen=True)
class EditorReleaseSource:
    """Selects the release of the editor of a run."""

    cooldown: timedelta
    now: datetime

    def select(self) -> EditorRelease:
        """Returns the newest stable release of the editor older than the cooldown.

        The release names the CLI of the same commit, because the CLI is
        part of the release that the cooldown applies to. Reads the update
        service and writes no file.

        Raises CommandError when the update service cannot be read or answers
        in an unknown form, or when no listed commit is old enough.
        """
        commit = _newest_commit_older_than(self.cooldown, self.now)
        return EditorRelease(commit=commit, cli_sha256=_fetch_cli_sha256(commit))


@dataclass(frozen=True)
class ProxyImageSource:
    """Selects the image of nginx of a run from what runs saw on Docker Hub."""

    # TODO: Add an option that starts with the releases of the last run,
    # for work without the network.

    cooldown: timedelta
    history: ImageHistory
    now: datetime

    def record_and_select(self) -> str:
        """Records the current image, and returns the newest seen image older than the cooldown.

        The image is returned with its digest.

        Adds the current image of the tag to the history first, so that a run
        that stops because no image is old enough still keeps what it saw.

        Raises CommandError when Docker Hub cannot be read or answers in an
        unknown form, when the history cannot be read or written, or when no
        image is old enough.
        """
        kept_images = self.history.add(_fetch_current_nginx_image())
        newest = _newest_old_enough(kept_images, self.cooldown, self.now)
        if newest is None:
            raise CommandError(
                f"no image of {NGINX_IMAGE} that a run saw is older than "
                f"{self.cooldown.days} days. {_cooldown_hint('nginx')}"
            )
        return f"{NGINX_IMAGE}@{newest.digest}"
