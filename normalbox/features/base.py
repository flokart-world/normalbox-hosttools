from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from ..errors import CommandError
from ..parsing import entry_context
from ..realm import Realm


class Integration(ABC):
    """A unit that connects the feature `source` to the feature `target`."""

    @property
    @abstractmethod
    def source(self) -> str: ...

    @property
    @abstractmethod
    def target(self) -> str: ...


class ImageLayer(ABC):
    """A layer that a feature adds to the image of the container.

    The Dockerfile of the layer gets the following build args:
    - BASE, the image that the layer builds on.
    - USER, the Unix user of the container, whose home is /home/$USER.
    - The build args that build_args returns. BASE and USER of the host
      tools replace the build args with the same names.

    The layer builds on the image that the workspace defines, or on the layer
    of another feature. The layer of the host tools builds on the last layer.
    The Dockerfile must end with USER $USER, because the next layer starts
    with the Unix user that the layer ends with.
    """

    def build_args(self) -> Mapping[str, str]:
        """Returns the values of the build args of the layer other than BASE and USER, by name.

        A layer may read the network to select a release. Raises CommandError
        when a value cannot be determined.
        """
        return {}

    @abstractmethod
    def write_context(self, *, directory: Path) -> None:
        """Writes the build context of the layer into the empty `directory`.

        The context must hold the file Dockerfile. Raises CommandError when
        the configurations of the feature do not give what the context needs.
        """


class EnvHandle:
    """A handle of an environment variable that a feature reserved.

    The handle holds no name. The ledger of the registry gives the feature
    and the name of each handle that it issued, so a handle that the
    registry did not issue names no variable.

    A recipe names a variable by a handle and not by a string, so that a
    feature cannot set a variable that it forgot to reserve. A recipe that
    sets a handle that its feature did not reserve, such as an EnvHandle()
    created directly or a handle of another feature, is rejected when the plan
    of a run with the feature is built.
    """

    __slots__ = ()


@dataclass(frozen=True, kw_only=True)
class EnvEntry:
    """What the ledger of a registry records for 1 handle of an environment variable."""

    feature_name: str
    env_name: str


class EnvReservation:
    """Reserves environment variables for 1 feature while a registry creates the feature."""

    def __init__(self) -> None:
        self._handles: dict[EnvHandle, str] = {}

    @property
    def handles(self) -> Mapping[EnvHandle, str]:
        """Returns the name of each handle that the feature reserved."""
        return MappingProxyType(self._handles)

    def reserve(self, name: str) -> EnvHandle:
        """Returns a new handle of the variable `name`, reserved for the feature."""
        handle = EnvHandle()
        self._handles[handle] = name
        return handle


@dataclass(frozen=True, kw_only=True)
class RecipeSpec:
    """What the container recipes get from a run."""

    workspace_name: str
    container_root: str
    container_home: str
    integrations: tuple[Integration, ...]


@dataclass(frozen=True, kw_only=True)
class BindMount:
    """A bind mount of `source` on the host to `target` in the container."""

    source: Path
    target: str
    read_only: bool = False


@dataclass(frozen=True, kw_only=True)
class ContainerContribution:
    """What a feature adds to the container in a run."""

    env: Mapping[EnvHandle, str] = field(default_factory=dict)
    # The paths in the container of named volumes, by the name of the volume within
    # the workspace.
    volumes: Mapping[str, str] = field(default_factory=dict)
    bind_mounts: tuple[BindMount, ...] = ()
    # The directories that must exist on the host before the container starts.
    host_directories: tuple[Path, ...] = ()
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))
        object.__setattr__(self, "volumes", MappingProxyType(dict(self.volumes)))


class ContainerRecipe(ABC):
    """A recipe of what a feature adds to the container in each run.

    A recipe adds environment variables, volumes and mounts to the
    container. It also gives the directories on the host that the mounts
    need, and warnings to the user.
    """

    @abstractmethod
    def contribute(self, spec: RecipeSpec) -> ContainerContribution:
        """Returns what the recipe adds to the container of the run of `spec`.

        Raises CommandError when the run cannot have the feature, for example
        when the host lacks what the feature needs.
        """


@dataclass(frozen=True, kw_only=True)
class CleanupSpec:
    """What the cleanup parts get from the cleanup of a run."""

    workspace_name: str
    # The limit of each command that the part runs.
    timeout_in_seconds: float


class Cleanup(ABC):
    """The part of a feature that stops what the feature leaves on the host after a run.

    The host tools run the part after a run that used the feature, before
    they remove the containers of the run. The containers can have stopped
    already, and only the files of the run can remain.
    """

    @abstractmethod
    def run(self, spec: CleanupSpec) -> None:
        """Stops what the feature left after the run of the workspace of `spec`.

        Raises CommandError when it fails. The part can run again for the
        same run after a failure, so it must also succeed when an earlier
        call stopped some or all of what the feature left.
        """


class App(ABC):
    """The part of a feature that runs as the app of the container, which the window shows.

    The command must run as long as the app runs, because the container
    stops when the command exits. The command gets the following environment
    variables:
    - NORMALBOX_WORKSPACE, the path of the workspace in the container.
    - NORMALBOX_APP_PORT, the port in the container that the app must
      serve the window on.
    - NORMALBOX_STATUS_DIR, the directory of the status of the start. The
      command must append each problem of the start as 1 line to the file
      problems in the directory. The command should append its output after
      the start of the app to the file start.log in the directory.

    The file /run/normalbox/token in the container holds the token that the
    app must require from the window.

    The window denies each request of the app for a permission that needs a
    prompt, such as the reading of the clipboard and notifications.
    """

    @abstractmethod
    def command(self) -> tuple[str, ...]:
        """Returns the command in the container that starts the app."""

    @abstractmethod
    def window_url(self, port: int) -> str:
        """Returns the URL that the window opens for the app on `port` of the host."""

    @abstractmethod
    def token_url(self, *, port: int, token: str) -> str:
        """Returns the URL that gives `token` to the app on `port` of the host.

        The browser opens the URL 1 time before the window, so that its
        profile keeps the token for the window.
        """

    @abstractmethod
    def responds(self, *, port: int, token: str) -> bool:
        """Returns whether the app on `port` of the host accepts `token` and can show the window."""


@dataclass(frozen=True, kw_only=True)
class FlavorScopedFeature:
    """A feature with its configurations in the global scope and in a flavor.

    The host tools do not merge the configuration in the global scope with
    the configuration in a flavor. A feature that takes both defines how
    they relate. A subclass narrows the type of `global_scoped_feature` to
    the class of its feature in the global scope, so that it reads the
    configuration in the global scope without a cast.
    """

    global_scoped_feature: "GlobalScopedFeature"

    @property
    def name(self) -> str:
        return self.global_scoped_feature.name

    @property
    def allowed_initiators(self) -> frozenset[Realm]:
        """Returns the realms whose settings can enable the global scoped feature."""
        return self.global_scoped_feature.allowed_initiators

    def image_layer(self) -> ImageLayer | None:
        """Returns the layer that the feature adds to the image, or None when it adds none."""
        return None

    def container_recipe(self) -> ContainerRecipe | None:
        """Returns the container recipe of the feature, or None when the feature has none."""
        return None

    def integrated_feature_names_by_key(self) -> Mapping[str, frozenset[str]]:
        """Returns the names of the integrated features, by the key of the configuration.

        An integrated feature is a feature whose integration with this
        feature applies. The names come from the configuration of this
        feature in the flavor.
        """
        return {}


@dataclass(frozen=True, kw_only=True)
class GlobalScopedFeature(ABC):
    """A feature with its configuration in the global scope."""

    unscoped_feature: "UnscopedFeature"

    @property
    def name(self) -> str:
        return self.unscoped_feature.name

    @property
    def allowed_initiators(self) -> frozenset[Realm]:
        """Returns the realms whose settings can enable the unscoped feature."""
        return self.unscoped_feature.allowed_initiators

    def app(self) -> App | None:
        """Returns the app of the unscoped feature, or None when it cannot be the app."""
        return self.unscoped_feature.app()

    def cleanup(self) -> Cleanup | None:
        """Returns the cleanup part of the feature, or None when the feature has none.

        The part gets no configuration in a flavor, because the cleanup can
        be unable to know the flavor of the run. The configuration in the
        global scope can differ from the one at the start of the run.
        """
        return None

    @abstractmethod
    def scope_to_flavor(self, *, config: object, context: str) -> FlavorScopedFeature:
        """Returns the feature with its configuration in a flavor.

        `config` is the value that `trust.yaml` gives to the feature in the
        flavor, at the place `context`, or an empty mapping when it gives
        none. The result has this feature as its global scoped feature. A
        required key that `config` lacks is recorded in the result, and the
        error is raised when the value of the key is used. Raises
        CommandError when `config` is not a valid configuration of the
        feature, when it does not fit the configuration in the global scope,
        or when the feature takes no configuration in a flavor and `config`
        is not an empty mapping.
        """


class UnscopedFeature(ABC):
    """A unit that the host tools add to a workspace, without the configuration of any scope."""

    @property
    @abstractmethod
    def name(self) -> str: ...

    @property
    @abstractmethod
    def allowed_initiators(self) -> frozenset[Realm]:
        """Returns the realms whose settings can enable the feature.

        The realm HOST covers every place in trust.yaml that enables a
        feature. A feature allows GUEST only when the guest may decide
        whether its workspace has the feature.
        """

    def __init__(self, reservation: EnvReservation) -> None:
        """Creates the feature. A registry passes `reservation` to it.

        A subclass reserves in `reservation` the environment variables that
        its layer sets in the image or its container recipe sets.
        """
        return None

    def app(self) -> App | None:
        """Returns the app of the feature, or None when the feature cannot be the app."""
        return None

    @abstractmethod
    def scope_globally(self, *, config: object, context: str) -> GlobalScopedFeature:
        """Returns the feature with its configuration in the global scope.

        `config` is the value that `trust.yaml` gives to the feature in the
        global scope, at the place `context`, or an empty mapping when it
        gives none. The result has this feature as its unscoped feature. A
        required key that `config` lacks is recorded in the result, and the
        error is raised when the value of the key is used. Raises
        CommandError when `config` is not a valid configuration of the
        feature, or when the feature takes no configuration in the global
        scope and `config` is not an empty mapping.
        """


@dataclass(frozen=True, kw_only=True)
class DependencySet:
    """A set of features, and integrations between the features.

    The features are in the order of their names, and no 2 of them have the
    same name.
    """

    features: tuple[FlavorScopedFeature, ...]
    integrations: tuple[Integration, ...] = ()

    def __post_init__(self) -> None:
        """Sorts `features` by name.

        A fixed order keeps the build cache of Docker for the same features,
        so the order does not depend on the creator of the set. Raises
        ValueError when 2 features have the same name.
        """
        by_name = {feature.name: feature for feature in self.features}
        if len(by_name) != len(self.features):
            raise ValueError("a dependency set has 2 features of the same name")
        object.__setattr__(self, "features", tuple(by_name[name] for name in sorted(by_name)))

    @property
    def feature_names(self) -> frozenset[str]:
        """Returns the names of the features."""
        return frozenset(feature.name for feature in self.features)

    @property
    def global_scoped_features(self) -> tuple[GlobalScopedFeature, ...]:
        """Returns the features without their configurations in a flavor, in the same order."""
        return tuple(feature.global_scoped_feature for feature in self.features)

    @property
    def image_layers(self) -> tuple[ImageLayer, ...]:
        """Returns the layers of the features, in the order of the build.

        A feature without a layer adds none.
        """
        layers = (feature.image_layer() for feature in self.features)
        return tuple(layer for layer in layers if layer is not None)


FeatureFactory = Callable[[EnvReservation], UnscopedFeature]


class UnscopedFeatureRegistry(Mapping[str, UnscopedFeature]):
    """The features that a host can use by name, and the integrations between them."""

    @property
    def env_ledger(self) -> Mapping[EnvHandle, EnvEntry]:
        """Returns the entry of each handle of an environment variable that the registry issued."""
        return self._env_ledger

    def __init__(
        self, *, feature_factories: Iterable[FeatureFactory], integrations: Iterable[Integration]
    ) -> None:
        """Creates the features with `feature_factories`.

        Raises ValueError when 2 features reserve the same environment
        variable, or when an integration names a feature that is not in the
        registry.
        """
        features_by_name: dict[str, UnscopedFeature] = {}
        env_owners: dict[str, str] = {}
        env_ledger: dict[EnvHandle, EnvEntry] = {}
        for factory in feature_factories:
            reservation = EnvReservation()
            feature = factory(reservation)
            for handle, env_name in reservation.handles.items():
                owner = env_owners.setdefault(env_name, feature.name)
                if owner != feature.name:
                    raise ValueError(
                        f"feature {feature.name} reserves {env_name}, which feature {owner}"
                        " reserved"
                    )
                env_ledger[handle] = EnvEntry(feature_name=feature.name, env_name=env_name)
            features_by_name[feature.name] = feature
        self._by_name = MappingProxyType(features_by_name)
        self._env_ledger = MappingProxyType(env_ledger)
        integration_list = tuple(integrations)
        for integration in integration_list:
            for name in (integration.source, integration.target):
                if name not in self._by_name:
                    raise ValueError(
                        f"integration of {integration.source} with {integration.target}"
                        f" names the unknown feature {name}"
                    )
        self._integrations = MappingProxyType(
            {
                (integration.source, integration.target): integration
                for integration in integration_list
            }
        )

    def __getitem__(self, name: str) -> UnscopedFeature:
        return self._by_name[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._by_name)

    def __len__(self) -> int:
        return len(self._by_name)

    def find_integration(self, *, source: str, target: str) -> Integration | None:
        """Returns the integration of `source` with `target`, or None when there is none."""
        return self._integrations.get((source, target))

    def find_name_without_integration(self, *, names: Iterable[str], target: str) -> str | None:
        """Returns the first of the sorted `names` without an integration with `target`, or None."""
        for name in sorted(names):
            if self.find_integration(source=name, target=target) is None:
                return name
        return None


def _replace_null_with_empty_mapping(config: object) -> object:
    return {} if config is None else config


class GlobalScopedFeatureRegistry(Mapping[str, GlobalScopedFeature]):
    """Each feature of an UnscopedFeatureRegistry with its configuration in the global scope.

    It also gives the integrations and the ledger of the environment
    variables of the UnscopedFeatureRegistry, so that a caller needs no
    UnscopedFeatureRegistry.
    """

    @property
    def env_ledger(self) -> Mapping[EnvHandle, EnvEntry]:
        """Returns the entry of each handle of an environment variable.

        The UnscopedFeatureRegistry of the features issued the handles.
        """
        return self._unscoped_feature_registry.env_ledger

    def __init__(
        self,
        *,
        unscoped_feature_registry: UnscopedFeatureRegistry,
        configs: Mapping[str, object],
        context: str,
    ) -> None:
        """Creates each feature of `unscoped_feature_registry` with its configuration in `configs`.

        `configs` maps the name of a feature to its configuration in the
        global scope, as trust.yaml gives it at the place `context`. A
        missing key or a null value gives an empty mapping. A key that is
        not the name of a feature in `unscoped_feature_registry` is ignored.
        Raises CommandError when a feature rejects its configuration.
        """
        self._unscoped_feature_registry = unscoped_feature_registry
        # Only the names of the registry are read from `configs`, because a
        # user can remove a custom feature from the host and keep its
        # configurations, so that the feature can be added again later.
        self._by_name = MappingProxyType(
            {
                name: feature.scope_globally(
                    config=_replace_null_with_empty_mapping(configs.get(name)),
                    context=entry_context(context=context, key=name),
                )
                for name, feature in unscoped_feature_registry.items()
            }
        )

    def __getitem__(self, name: str) -> GlobalScopedFeature:
        return self._by_name[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._by_name)

    def __len__(self) -> int:
        return len(self._by_name)

    def find_integration(self, *, source: str, target: str) -> Integration | None:
        """Returns the integration of `source` with `target`, or None when there is none."""
        return self._unscoped_feature_registry.find_integration(source=source, target=target)

    def find_app(self, name: str) -> App | None:
        """Returns the app of the feature `name`, or None when there is no such app."""
        feature = self._by_name.get(name)
        return None if feature is None else feature.app()

    def require_app(self, name: str) -> App:
        """Returns the app of the feature `name`.

        Raises CommandError when the registry has no feature `name` or the
        feature has no app, for example when another version of the host
        tools gave the name.
        """
        app = self.find_app(name)
        if app is None:
            raise CommandError(f"the host tools have no app of feature {name}")
        return app

    def find_name_without_integration(self, *, names: Iterable[str], target: str) -> str | None:
        """Returns the first of the sorted `names` without an integration with `target`, or None."""
        return self._unscoped_feature_registry.find_name_without_integration(
            names=names, target=target
        )


class FlavorScopedFeatureRegistry(Mapping[str, FlavorScopedFeature]):
    """Each feature of a GlobalScopedFeatureRegistry with its configuration in a flavor.

    It also gives the integrations of the GlobalScopedFeatureRegistry, so
    that a caller needs no GlobalScopedFeatureRegistry.
    """

    def __init__(
        self,
        *,
        global_scoped_feature_registry: GlobalScopedFeatureRegistry,
        configs: Mapping[str, object],
        context: str,
    ) -> None:
        """Scopes each feature of `global_scoped_feature_registry` to a flavor.

        `configs` maps the name of a feature to its configuration in a
        flavor, as trust.yaml gives it at the place `context`. A missing key
        or a null value gives an empty mapping. A key that is not the name of
        a feature in `global_scoped_feature_registry` is ignored. Raises
        CommandError when a feature rejects its configuration.
        """
        self._global_scoped_feature_registry = global_scoped_feature_registry
        # A flavor holds the configuration of each feature, also of a
        # feature that it does not add, because config.yaml can add the
        # feature.
        self._by_name = MappingProxyType(
            {
                name: feature.scope_to_flavor(
                    config=_replace_null_with_empty_mapping(configs.get(name)),
                    context=entry_context(context=context, key=name),
                )
                for name, feature in global_scoped_feature_registry.items()
            }
        )

    def __getitem__(self, name: str) -> FlavorScopedFeature:
        return self._by_name[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._by_name)

    def __len__(self) -> int:
        return len(self._by_name)

    def select(
        self, feature_names: Iterable[str], *, integrations: Iterable[Integration] = ()
    ) -> DependencySet:
        """Returns the set of the features `feature_names` and of `integrations`.

        Raises KeyError when the registry has no feature of a name in
        `feature_names`.
        """
        return DependencySet(
            features=tuple(self[name] for name in set(feature_names)),
            integrations=tuple(integrations),
        )

    def find_integration(self, *, source: str, target: str) -> Integration | None:
        """Returns the integration of `source` with `target`, or None when there is none."""
        return self._global_scoped_feature_registry.find_integration(source=source, target=target)
