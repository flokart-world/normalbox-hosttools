import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from .. import HOSTTOOLS_ROOT
from ..configuration_scope import ConfigurationScope, check_no_configuration
from ..errors import CommandError
from ..parsing import MappingReader, MissingKey, check_mapping, entry_context, require
from ..realm import Realm
from .base import FlavorScopedFeature, GlobalScopedFeature, ImageLayer, UnscopedFeature

_NAME = "git"
_LAYER_SOURCE_DIR = HOSTTOOLS_ROOT / "image" / "features" / "git"
_GITCONFIG_FILE_NAME = "gitconfig"

# The sections and the variables that `git config` 2.47 accepts. git also
# reads a section with '.', which is a deprecated form of a subsection.
_SECTION_RE = re.compile(r"[A-Za-z0-9-]+")
_VARIABLE_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
# git cannot read a newline or NUL in a subsection, even when it is escaped.
_SUBSECTION_RE = re.compile(r"[^\n\0]*")
_NAME_RULE = (
    "the form section.variable or section.subsection.variable. The section must have only"
    " letters, digits and '-'. The variable must have only letters, digits and '-', and must"
    " start with a letter. The subsection must have no newline and no NUL."
)

GitValue = str | bool | int


@dataclass(frozen=True, kw_only=True)
class GitName:
    """The name of a setting of git, such as user.name, which `git config` takes."""

    section: str
    # None when the name has no subsection. An empty subsection is a
    # subsection of its own in git.
    subsection: str | None
    variable: str


@dataclass(frozen=True)
class GitGlobalConfiguration:
    # The values of /etc/gitconfig, by the names of the settings.
    system: Mapping[GitName, GitValue] | MissingKey

    def __post_init__(self) -> None:
        if not isinstance(self.system, MissingKey):
            object.__setattr__(self, "system", MappingProxyType(dict(self.system)))


def _split_name(name: str) -> GitName | None:
    """Returns the parts of the name `name` of a setting, or None when `name` is invalid.

    The section ends at the first '.' and the variable starts after the last
    '.', so the subsection may have '.', as in
    url.https://example.com/.insteadOf.
    """
    section, dot, rest = name.partition(".")
    middle, last_dot, variable = rest.rpartition(".")
    subsection = middle if last_dot else None
    if not (
        dot
        and _SECTION_RE.fullmatch(section)
        and _VARIABLE_RE.fullmatch(variable)
        and (subsection is None or _SUBSECTION_RE.fullmatch(subsection))
    ):
        return None
    return GitName(section=section, subsection=subsection, variable=variable)


def _parse_value(value: object, *, context: str) -> GitValue:
    if not isinstance(value, str | bool | int):
        raise CommandError(f"{context} must be a string, a boolean or an integer")
    if isinstance(value, str) and "\0" in value:
        # git 2.47 reads a value only up to NUL, and reports no error.
        raise CommandError(f"{context} must not have NUL")
    return value


def _parse_system(value: object, *, context: str) -> dict[GitName, GitValue]:
    system: dict[GitName, GitValue] = {}
    # git ignores the case of a section and of a variable, so 2 names that
    # differ only there would give 1 setting 2 values.
    names_by_folded_name: dict[tuple[str, str | None, str], str] = {}
    for name, item in check_mapping(value, context=context).items():
        if not isinstance(name, str):
            raise CommandError(f"{context} has a name of type {type(name).__name__}")
        git_name = _split_name(name)
        if git_name is None:
            raise CommandError(
                f"{context} has an invalid name: {name!r}. A name must have {_NAME_RULE}"
            )
        folded_name = (git_name.section.lower(), git_name.subsection, git_name.variable.lower())
        if folded_name in names_by_folded_name:
            raise CommandError(
                f"{context} has the names {names_by_folded_name[folded_name]!r} and {name!r},"
                " which git reads as 1 name"
            )
        names_by_folded_name[folded_name] = name
        system[git_name] = _parse_value(item, context=entry_context(context=context, key=name))
    return system


def _parse_global_configuration(value: object, *, context: str) -> GitGlobalConfiguration:
    with MappingReader(context=context, value=value) as reader:
        return GitGlobalConfiguration(
            system=reader.required_on_use(key="system", parse=_parse_system)
        )


def _quote_subsection(subsection: str) -> str:
    escaped = subsection.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _format_header(git_name: GitName) -> str:
    if git_name.subsection is None:
        return f"[{git_name.section}]"
    return f"[{git_name.section} {_quote_subsection(git_name.subsection)}]"


def _quote_value(value: GitValue) -> str:
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    escaped = (
        text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    )
    return f'"{escaped}"'


def format_gitconfig(system: Mapping[GitName, GitValue]) -> str:
    """Returns the content of a file of git with the values of `system`, by their names.

    The file has the same bytes for the same values, in any order of their
    names.
    """
    lines_by_header: dict[str, list[str]] = {}
    for git_name, value in system.items():
        lines_by_header.setdefault(_format_header(git_name), []).append(
            f"\t{git_name.variable} = {_quote_value(value)}"
        )
    return "".join(
        f"{header}\n" + "".join(f"{line}\n" for line in sorted(lines))
        for header, lines in sorted(lines_by_header.items())
    )


class GitImageLayer(ImageLayer):
    """The layer that puts the values of the global configuration of git in /etc/gitconfig."""

    def __init__(self, configuration: GitGlobalConfiguration) -> None:
        self._configuration = configuration

    def write_context(self, *, directory: Path) -> None:
        """Writes the Dockerfile and the file gitconfig into `directory`.

        Raises CommandError when the configuration of git in the global scope
        has no system.
        """
        system = require(self._configuration.system)
        shutil.copyfile(_LAYER_SOURCE_DIR / "Dockerfile", directory / "Dockerfile")
        (directory / _GITCONFIG_FILE_NAME).write_text(format_gitconfig(system), encoding="utf-8")


@dataclass(frozen=True, kw_only=True)
class GitFlavorScopedFeature(FlavorScopedFeature):
    """The feature git in a flavor, where it takes no configuration."""

    global_scoped_feature: "GitGlobalScopedFeature"

    def image_layer(self) -> ImageLayer:
        return GitImageLayer(self.global_scoped_feature.configuration)


@dataclass(frozen=True, kw_only=True)
class GitGlobalScopedFeature(GlobalScopedFeature):
    """The feature git with its configuration in the global scope."""

    configuration: GitGlobalConfiguration

    def scope_to_flavor(self, *, config: object, context: str) -> GitFlavorScopedFeature:
        """Returns the feature in a flavor.

        Raises CommandError when `config` is not an empty mapping, because
        the feature takes no configuration in a flavor.
        """
        check_no_configuration(
            config, context=context, feature_name=_NAME, scope=ConfigurationScope.FLAVOR
        )
        return GitFlavorScopedFeature(global_scoped_feature=self)


class GitUnscopedFeature(UnscopedFeature):
    """The configuration of git that the host gives to the whole system of the container."""

    name = _NAME
    # The global scope can hold values that the host gives only to some
    # workspaces, such as the name of an author, so only the host may decide
    # which workspaces get them.
    allowed_initiators = frozenset({Realm.HOST})

    def scope_globally(self, *, config: object, context: str) -> GitGlobalScopedFeature:
        return GitGlobalScopedFeature(
            unscoped_feature=self,
            configuration=_parse_global_configuration(config, context=context),
        )
