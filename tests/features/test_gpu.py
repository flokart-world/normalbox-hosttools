import unittest
from pathlib import Path
from unittest import mock

from normalbox.cdi_device_name import CdiDeviceName
from normalbox.errors import CommandError
from normalbox.features.base import ContainerContribution, RecipeSpec
from normalbox.features.gpu import GpuFlavorConfiguration, GpuGlobalConfiguration
from normalbox.parsing import MissingKey
from tests.docker_client_fixtures import TEST_DOCKER_CLIENT
from tests.trust_fixtures import scope_builtin_feature_globally

_GLOBAL_CONTEXT = "configurations.gpu"
_FLAVOR_CONTEXT = "flavors.f.configurations.gpu"
_SPEC = RecipeSpec(
    workspace_name="ws",
    container_root="/workspaces/ws",
    container_home="/home/dev",
    runtime_dir=Path("/run/user/1000/normalbox/ws/features/gpu"),
    warn=mock.Mock(),
    integrations=(),
    docker_client=TEST_DOCKER_CLIENT,
)


def _scope_globally(config):
    return scope_builtin_feature_globally("gpu", config=config)


def _scope_to_flavor(config, *, global_config=None):
    return _scope_globally({} if global_config is None else global_config).scope_to_flavor(
        config=config, context=_FLAVOR_CONTEXT
    )


def _contribute(config, *, global_config=None):
    recipe = _scope_to_flavor(config, global_config=global_config).container_recipe()
    return recipe.contribute(_SPEC)


class GpuConfigurationTest(unittest.TestCase):
    def test_each_scope_gives_its_devices(self):
        devices = ["nvidia.com/gpu=all", "nvidia.com/gpu=0:1"]
        self.assertEqual(
            _scope_globally({"devices": devices}).configuration,
            GpuGlobalConfiguration(devices=tuple(map(CdiDeviceName, devices))),
        )
        self.assertEqual(
            _scope_to_flavor({"devices": devices}).configuration,
            GpuFlavorConfiguration(devices=tuple(map(CdiDeviceName, devices))),
        )

    def test_the_global_scope_without_devices_records_the_missing_key(self):
        self.assertEqual(
            _scope_globally({}).configuration,
            GpuGlobalConfiguration(devices=MissingKey(context=_GLOBAL_CONTEXT, key="devices")),
        )

    def test_a_flavor_without_devices_gives_none(self):
        self.assertEqual(_scope_to_flavor({}).configuration, GpuFlavorConfiguration(devices=None))

    def test_rejects_an_invalid_configuration_in_each_scope(self):
        cases = {
            "not a list": ("nvidia.com/gpu=all", r"\.devices must be a list$"),
            "empty list": ([], r"\.devices must be a list with 1 or more items$"),
            "item not a string": ([1], r"\.devices has an item of type int$"),
            "item twice": (
                ["nvidia.com/gpu=all", "nvidia.com/gpu=all"],
                r"\.devices has 'nvidia\.com/gpu=all' twice$",
            ),
            "path of the host": (["/dev/mem"], r"\.devices has an invalid item: '/dev/mem'"),
            "mapping of a path": (
                ["/dev/mem:/dev/mem"],
                r"\.devices has an invalid item: '/dev/mem:/dev/mem'",
            ),
            "name without a vendor": (["gpu=all"], r"\.devices has an invalid item"),
            "name without a device": (["nvidia.com/gpu"], r"\.devices has an invalid item"),
            "vendor that starts with a digit": (["1vendor/gpu=all"], r"\.devices has an invalid"),
            "device that ends with ':'": (["nvidia.com/gpu=0:"], r"\.devices has an invalid"),
            "character outside the rule": (["nvidia.com/gpu=a b"], r"\.devices has an invalid"),
        }
        for context, scope_with_config in (
            (_GLOBAL_CONTEXT, _scope_globally),
            (_FLAVOR_CONTEXT, _scope_to_flavor),
        ):
            for name, (devices, pattern) in cases.items():
                with (
                    self.subTest(context=context, case=name),
                    self.assertRaisesRegex(CommandError, f"^{context}{pattern}"),
                ):
                    scope_with_config({"devices": devices})

    def test_rejects_an_unknown_key_in_each_scope(self):
        with self.assertRaisesRegex(CommandError, "^configurations.gpu has unknown keys: 'count'$"):
            _scope_globally({"count": 1})
        with self.assertRaisesRegex(CommandError, f"^{_FLAVOR_CONTEXT} has unknown keys: 'count'$"):
            _scope_to_flavor({"count": 1})


class GpuContainerRecipeTest(unittest.TestCase):
    def test_the_container_gets_the_devices_of_the_global_scope(self):
        self.assertEqual(
            _contribute({}, global_config={"devices": ["nvidia.com/gpu=all"]}),
            ContainerContribution(cdi_devices=(CdiDeviceName("nvidia.com/gpu=all"),)),
        )

    def test_the_devices_of_the_flavor_replace_the_devices_of_the_global_scope(self):
        self.assertEqual(
            _contribute(
                {"devices": ["nvidia.com/gpu=1"]},
                global_config={"devices": ["nvidia.com/gpu=all", "nvidia.com/gpu=0"]},
            ),
            ContainerContribution(cdi_devices=(CdiDeviceName("nvidia.com/gpu=1"),)),
        )

    def test_the_container_gets_the_devices_of_the_flavor_without_a_global_configuration(self):
        self.assertEqual(
            _contribute({"devices": ["nvidia.com/gpu=0"]}),
            ContainerContribution(cdi_devices=(CdiDeviceName("nvidia.com/gpu=0"),)),
        )

    def test_a_run_without_devices_in_either_scope_fails(self):
        with self.assertRaisesRegex(
            CommandError, r"^configurations\.gpu must have the keys: devices$"
        ):
            _contribute({})
