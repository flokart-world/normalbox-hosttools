import contextlib
import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from normalbox import HOSTTOOLS_ROOT, images
from normalbox.builtin_registry import BUILTIN_UNSCOPED_REGISTRY
from normalbox.errors import CommandError
from normalbox.features.git import (
    GitGlobalConfiguration,
    GitImageLayer,
    GitName,
    format_gitconfig,
)
from normalbox.guest_config import GuestConfig
from normalbox.parsing import MissingKey
from normalbox.trust import parse_trust
from normalbox.workspace import Workspace
from tests import TESTS_ROOT
from tests.dev_user_image_fixtures import build_dev_user_image, dev_user_dockerfile
from tests.docker_build_fixtures import assert_declares_every_build_arg, with_check_call
from tests.grant_fixtures import make_grant
from tests.trust_fixtures import scope_builtin_feature_globally
from tests.yaml_fixtures import yaml_document

LAYER_DOCKERFILE = HOSTTOOLS_ROOT / "normalbox" / "features" / "git" / "image" / "Dockerfile"
_USER_NAME = GitName(section="user", subsection=None, variable="name")
_USER_EMAIL = GitName(section="user", subsection=None, variable="email")
_SYSTEM = {_USER_NAME: "AI of Example", _USER_EMAIL: "ai@example.com"}


def _scope_globally(config):
    return scope_builtin_feature_globally("git", config=config)


def _scope_to_flavor(global_config, *, config=None):
    """Returns git with `global_config` in the global scope, and `config` in the flavor f."""
    return _scope_globally(global_config).scope_to_flavor(
        config={} if config is None else config, context="flavors.f.configurations.git"
    )


class GitConfigurationTest(unittest.TestCase):
    def test_the_global_configuration_gives_the_values_by_the_parts_of_their_names(self):
        self.assertEqual(
            _scope_globally(
                {
                    "system": {
                        "user.name": "AI of Example",
                        "commit.gpgSign": False,
                        "core.abbrev": 12,
                        "url.https://gitlab.example.com/.insteadOf": "git@gitlab.example.com:",
                        "branch..merge": "x",
                    }
                },
            ).configuration,
            GitGlobalConfiguration(
                system={
                    _USER_NAME: "AI of Example",
                    GitName(section="commit", subsection=None, variable="gpgSign"): False,
                    GitName(section="core", subsection=None, variable="abbrev"): 12,
                    GitName(
                        section="url",
                        subsection="https://gitlab.example.com/",
                        variable="insteadOf",
                    ): "git@gitlab.example.com:",
                    GitName(section="branch", subsection="", variable="merge"): "x",
                }
            ),
        )

    def test_a_configuration_without_the_system_records_the_missing_key(self):
        self.assertEqual(
            _scope_globally({}).configuration,
            GitGlobalConfiguration(system=MissingKey(context="configurations.git", key="system")),
        )

    def test_the_feature_takes_no_configuration_in_a_flavor(self):
        with self.assertRaisesRegex(
            CommandError,
            r"^flavors\.f\.configurations\.git is not allowed, because feature git has no"
            " settings in a flavor$",
        ):
            _scope_to_flavor({}, config={"system": {}})

    def test_the_values_are_read_only(self):
        configuration = GitGlobalConfiguration(system=_SYSTEM)
        with self.assertRaises(TypeError):
            configuration.system[_USER_NAME] = "AI"

    def test_trust_yaml_gives_the_configuration(self):
        trust = parse_trust(
            yaml_document({"configurations": {"git": {"system": {"user.name": "AI of Example"}}}}),
            unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
        )
        self.assertEqual(
            trust.global_scoped_feature_registry["git"].configuration,
            GitGlobalConfiguration(system={_USER_NAME: "AI of Example"}),
        )

    def test_rejects_invalid_configurations(self):
        name_rule = "A name must have the form section.variable or section.subsection.variable"
        cases = {
            "unknown key": ({"system": {}, "global": {}}, "has unknown keys: 'global'"),
            "system not a mapping": (
                {"system": ["user.name"]},
                r"^configurations\.git\.system must be a mapping$",
            ),
            "name not a string": ({"system": {1: "x"}}, "has a name of type int$"),
            "name without a dot": ({"system": {"user": "x"}}, f"'user'. {name_rule}"),
            "empty section": ({"system": {".name": "x"}}, f"'.name'. {name_rule}"),
            "section with a space": (
                {"system": {"us er.name": "x"}},
                f"'us er.name'. {name_rule}",
            ),
            "variable that starts with a digit": ({"system": {"user.1name": "x"}}, name_rule),
            "variable with an underscore": ({"system": {"user.first_name": "x"}}, name_rule),
            "subsection with a newline": ({"system": {"url.a\nb.insteadOf": "x"}}, name_rule),
            "subsection with NUL": ({"system": {"url.a\0b.insteadOf": "x"}}, name_rule),
            "names that differ only in case": (
                {"system": {"user.name": "a", "User.Name": "b"}},
                "has the names 'user.name' and 'User.Name', which git reads as 1 name$",
            ),
            "float value": (
                {"system": {"core.abbrev": 1.5}},
                r"^configurations\.git\.system\.core\.abbrev must be a string, a boolean or an"
                " integer$",
            ),
            "null value": ({"system": {"user.name": None}}, "must be a string, a boolean"),
            "list value": ({"system": {"user.name": ["a"]}}, "must be a string, a boolean"),
            "value with NUL": (
                {"system": {"user.name": "a\0b"}},
                r"^configurations\.git\.system\.user\.name must not have NUL$",
            ),
        }
        for label, (value, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                _scope_globally(value)

    def test_accepts_names_that_differ_in_the_case_of_the_subsection(self):
        system = _scope_globally(
            {"system": {"url.A.insteadOf": "a", "url.a.insteadOf": "b"}}
        ).configuration.system
        self.assertEqual(sorted(name.subsection for name in system), ["A", "a"])


class FormatGitconfigTest(unittest.TestCase):
    def test_groups_the_values_by_section_in_a_fixed_order(self):
        content = format_gitconfig(
            {
                _USER_NAME: "AI",
                GitName(
                    section="url", subsection="https://g.example/", variable="insteadOf"
                ): "git@g.example:",
                GitName(section="core", subsection=None, variable="abbrev"): 12,
                _USER_EMAIL: "ai@example.com",
                GitName(section="commit", subsection=None, variable="gpgSign"): True,
                GitName(section="pull", subsection=None, variable="rebase"): False,
                GitName(section="branch", subsection="", variable="merge"): "x",
            }
        )
        self.assertEqual(
            content,
            (TESTS_ROOT / "features" / "git" / "grouped.gitconfig").read_text(),
        )

    def test_the_content_does_not_depend_on_the_order_of_the_names(self):
        self.assertEqual(
            format_gitconfig(_SYSTEM), format_gitconfig(dict(reversed(_SYSTEM.items())))
        )

    def test_escapes_the_values_and_the_subsections(self):
        name = GitName(section="url", subsection='a\\b"c', variable="insteadOf")
        self.assertEqual(
            format_gitconfig({name: 'd\\e"f\ng\th'}),
            '[url "a\\\\b\\"c"]\n\tinsteadOf = "d\\\\e\\"f\\ng\\th"\n',
        )

    def test_git_reads_the_values_back(self):
        system = (
            parse_trust(
                yaml_document(
                    {
                        "configurations": {
                            "git": {
                                "system": {
                                    "user.name": 'a\\b"c\nd\te #; f',
                                    'url.g\\h"i. j.insteadOf': " k ",
                                    "Core.Abbrev": 12,
                                    "commit.gpgSign": True,
                                    "branch..merge": "",
                                }
                            }
                        }
                    }
                ),
                unscoped_feature_registry=BUILTIN_UNSCOPED_REGISTRY,
            )
            .global_scoped_feature_registry["git"]
            .configuration.system
        )
        with tempfile.TemporaryDirectory() as directory_name:
            path = Path(directory_name) / "gitconfig"
            path.write_text(format_gitconfig(system), encoding="utf-8")
            output = subprocess.run(
                ["git", "config", "--file", os.fspath(path), "--list", "--null"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
        entries = dict(entry.split("\n", 1) for entry in output.split("\0") if entry)
        self.assertEqual(
            entries,
            {
                "user.name": 'a\\b"c\nd\te #; f',
                'url.g\\h"i. j.insteadof': " k ",
                "core.abbrev": "12",
                "commit.gpgsign": "true",
                "branch..merge": "",
            },
        )


class GitImageLayerTest(unittest.TestCase):
    def test_the_feature_has_the_layer(self):
        self.assertIsInstance(_scope_to_flavor({}).image_layer(), GitImageLayer)

    def test_the_context_holds_the_dockerfile_and_the_values_of_the_global_scope(self):
        layer = _scope_to_flavor(
            {"system": {"user.name": "AI of Example", "user.email": "ai@example.com"}}
        ).image_layer()
        with tempfile.TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            layer.write_context(directory=directory)
            self.assertEqual(
                sorted(path.name for path in directory.iterdir()), ["Dockerfile", "gitconfig"]
            )
            self.assertEqual((directory / "Dockerfile").read_text(), LAYER_DOCKERFILE.read_text())
            self.assertEqual((directory / "gitconfig").read_text(), format_gitconfig(_SYSTEM))

    def test_the_layer_requires_the_system(self):
        with (
            tempfile.TemporaryDirectory() as directory_name,
            self.assertRaisesRegex(
                CommandError,
                r"^configurations\.git must have the keys: system$",
            ),
        ):
            _scope_to_flavor({}).image_layer().write_context(directory=Path(directory_name))

    def test_the_dockerfile_declares_every_build_arg_of_the_command(self):
        ws = Workspace(make_grant(name="ws", path=Path("/w/ws")))
        with images.layer_build_commands(
            ws=ws,
            config=GuestConfig(),
            image_layers=(GitImageLayer(GitGlobalConfiguration(system=_SYSTEM)),),
            no_cache=False,
        ) as commands:
            assert_declares_every_build_arg(
                test=self, dockerfile_text=LAYER_DOCKERFILE.read_text(), command=commands[0]
            )


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to build images with Docker",
)
class BuildGitLayerTest(unittest.TestCase):
    @classmethod
    @contextlib.contextmanager
    def layer_command(cls):
        """Gives the command that builds the layer of git."""
        with images.layer_build_commands(
            ws=cls.ws,
            config=GuestConfig(user="dev"),
            image_layers=(GitImageLayer(GitGlobalConfiguration(system=_SYSTEM)),),
            no_cache=False,
        ) as commands:
            yield commands[0]

    @classmethod
    def setUpClass(cls):
        cls.ws = Workspace(make_grant(name=f"test-{uuid.uuid4().hex[:12]}", path=Path("/w")))
        cls.layer_image = images.feature_image_name(ws=cls.ws, index=0)
        for image_name in (images.base_image_name(cls.ws), cls.layer_image):
            cls.addClassCleanup(
                subprocess.run, ["docker", "rmi", "-f", image_name], capture_output=True
            )
        build_dev_user_image(
            images.base_image_name(cls.ws), dockerfile=dev_user_dockerfile("USER dev")
        )
        with cls.layer_command() as command:
            cls.result = subprocess.run(command, text=True, capture_output=True)

    def run_shell(self, script):
        """Returns the output of `script`, which runs in the image of the layer."""
        return subprocess.run(
            ["docker", "run", "--rm", self.layer_image, "sh", "-c", script],
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    def test_passes_the_build_checks(self):
        with self.layer_command() as command:
            result = subprocess.run(with_check_call(command), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_the_layer_ends_as_the_user(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        self.assertEqual(self.run_shell("id -un"), "dev\n")

    def test_the_image_has_the_values_in_etc_gitconfig_that_only_root_can_write(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        self.assertEqual(
            self.run_shell('stat -c "%U %a" /etc/gitconfig && cat /etc/gitconfig'),
            "root 644\n" + format_gitconfig(_SYSTEM),
        )


if __name__ == "__main__":
    unittest.main()
