"""Defines the sides of the boundary of the isolation."""

from enum import Enum


class Realm(Enum):
    """A side of the boundary of the isolation, which tells who can write a setting.

    The guest is the whole isolated environment, such as the containers of a
    workspace. The realm of a setting is the realm of the least trusted
    writer of the setting. A setting that both the person on the host and
    the guest can write therefore belongs to GUEST.
    """

    # The settings that only the person on the host can write, such as
    # trust.yaml.
    HOST = "the host"
    # The settings that the guest can write, such as config.yaml.
    GUEST = "the guest"
