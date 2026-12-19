from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from ..cdi_device_name import CDI_DEVICE_NAME_RULE, CdiDeviceName
from ..errors import CommandError
from ..parsing import MappingReader, MissingKey, parse_unique_strings, require
from ..realm import Realm
from ..terminal_text import quote_untrusted_text
from .base import (
    ContainerContribution,
    ContainerRecipe,
    FlavorScopedFeature,
    GlobalScopedFeature,
    NameEffect,
    RecipeSpec,
    UnscopedFeature,
)

_NAME = "gpu"
_DEVICES_KEY = "devices"


@dataclass(frozen=True)
class GpuGlobalConfiguration:
    devices: tuple[CdiDeviceName, ...] | MissingKey


@dataclass(frozen=True)
class GpuFlavorConfiguration:
    # None when the flavor does not set the devices, so that the flavor
    # takes the devices of the global scope.
    devices: tuple[CdiDeviceName, ...] | None


def _parse_device(item: str, *, context: str) -> CdiDeviceName:
    try:
        return CdiDeviceName(item)
    except ValueError:
        raise CommandError(
            f"{context} has an invalid item: {quote_untrusted_text(item)}. An item must have"
            f" {CDI_DEVICE_NAME_RULE}."
        ) from None


def _parse_devices(value: object, *, context: str) -> tuple[CdiDeviceName, ...]:
    items = parse_unique_strings(value, context=context)
    if not items:
        raise CommandError(f"{context} must be a list with 1 or more items")
    return tuple(_parse_device(item, context=context) for item in items)


def _parse_global_configuration(value: object, *, context: str) -> GpuGlobalConfiguration:
    with MappingReader(context=context, value=value) as reader:
        return GpuGlobalConfiguration(
            devices=reader.required_on_use(key=_DEVICES_KEY, parse=_parse_devices)
        )


def _parse_flavor_configuration(value: object, *, context: str) -> GpuFlavorConfiguration:
    with MappingReader(context=context, value=value) as reader:
        return GpuFlavorConfiguration(
            devices=reader.optional(key=_DEVICES_KEY, parse=_parse_devices, default=None)
        )


class GpuContainerRecipe(ContainerRecipe):
    def __init__(self, devices: tuple[CdiDeviceName, ...] | MissingKey) -> None:
        self._devices = devices

    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        return ContainerContribution(cdi_devices=require(self._devices))


@dataclass(frozen=True, kw_only=True)
class GpuFlavorScopedFeature(FlavorScopedFeature):
    global_scoped_feature: "GpuGlobalScopedFeature"
    configuration: GpuFlavorConfiguration

    @property
    def devices(self) -> tuple[CdiDeviceName, ...] | MissingKey:
        """Returns the devices of the flavor, or else the devices of the global scope."""
        if self.configuration.devices is not None:
            return self.configuration.devices
        return self.global_scoped_feature.configuration.devices

    def container_recipe(self) -> ContainerRecipe:
        return GpuContainerRecipe(self.devices)


@dataclass(frozen=True, kw_only=True)
class GpuGlobalScopedFeature(GlobalScopedFeature):
    configuration: GpuGlobalConfiguration

    def paths_that_no_workspace_may_overlap(self) -> tuple[Path, ...]:
        return ()

    def scope_to_flavor(self, *, config: object, context: str) -> GpuFlavorScopedFeature:
        return GpuFlavorScopedFeature(
            global_scoped_feature=self,
            configuration=_parse_flavor_configuration(config, context=context),
        )


class GpuUnscopedFeature(UnscopedFeature):
    name = _NAME
    # A device gives the box a path to a driver in the kernel of the host,
    # so only the host decides which workspace gets one.
    name_effects_by_realm = MappingProxyType(
        {Realm.HOST: NameEffect.ENABLES, Realm.GUEST: NameEffect.REQUESTS}
    )

    def scope_globally(self, *, config: object, context: str) -> GpuGlobalScopedFeature:
        return GpuGlobalScopedFeature(
            unscoped_feature=self,
            configuration=_parse_global_configuration(config, context=context),
        )
