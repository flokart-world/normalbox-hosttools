"""Selects the image of nginx for a run.

A run uses the current image of the tag. The image stays fixed for the
whole run, so that an image pushed during the run does not change what the
containers use.
"""

import re

from .errors import CommandError
from .http_json import fetch_json

NGINX_REPOSITORY = "nginx"
NGINX_TAG = "alpine"
NGINX_IMAGE = f"{NGINX_REPOSITORY}:{NGINX_TAG}"
DOCKER_HUB_NGINX_TAG_URL = (
    f"https://hub.docker.com/v2/repositories/library/{NGINX_REPOSITORY}/tags/{NGINX_TAG}"
)

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


def select_nginx_image() -> str:
    """Returns the current image of the tag of nginx, with its digest.

    Raises CommandError when Docker Hub cannot be read or answers in an
    unknown form.
    """
    tag = fetch_json(DOCKER_HUB_NGINX_TAG_URL)
    digest = tag.get("digest") if isinstance(tag, dict) else None
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise CommandError(f"Docker Hub gave no valid digest for {NGINX_IMAGE}")
    return f"{NGINX_IMAGE}@{digest}"
