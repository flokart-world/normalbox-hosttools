from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType

from ..app_endpoint import AppEndpoint
from ..cdi_device_name import CdiDeviceName
from ..docker_client import DockerClient
from ..entry_names import ENTRY_NAME_RE, ENTRY_NAME_RULE
from ..errors import CommandError
from ..parsing import entry_context
from ..realm import Realm


class NameEffect(Enum):
    """What a name of a feature in the settings of a realm does."""

    ENABLES = "enables"
    # The name enables nothing. It is valid only when the settings of
    # another realm enable the feature.
    REQUESTS = "requests"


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
    feature_name: str
    env_name: str


class EnvReservation:
    """Reserves environment variables for 1 feature while a registry creates the feature."""

    def __init__(self) -> None:
        self._names_by_handle: dict[EnvHandle, str] = {}

    @property
    def names_by_handle(self) -> Mapping[EnvHandle, str]:
        return MappingProxyType(self._names_by_handle)

    def reserve(self, name: str) -> EnvHandle:
        """Returns a new handle of the variable `name`, reserved for the feature."""
        handle = EnvHandle()
        self._names_by_handle[handle] = name
        return handle


@dataclass(frozen=True, kw_only=True)
class RecipeSpec:
    """What the container recipes get from a run."""

    workspace_name: str
    container_root: str
    container_home: str
    runtime_dir: Path
    # Must be callable from any thread.
    warn: Callable[[str], None]
    integrations: tuple[Integration, ...]
    docker_client: DockerClient


@dataclass(frozen=True, kw_only=True)
class BindMount:
    """A bind mount of `source` on the host to `target` in the container."""

    source: Path
    target: str
    read_only: bool = False


@dataclass(frozen=True, kw_only=True)
class WorkspaceVolumeMount:
    """A mount of the volume `name` of the feature to `target` in the container.

    Each workspace has its own volume of this name. Without `external`, the
    start of the container creates the volume when the volume does not
    exist, and the volume stays after a run. With `external`, the start of
    the container does not create the volume, so the volume must exist
    before the start. `feature_volume_name` of docker_names gives the name
    that Docker has for the volume.
    """

    name: str
    target: str
    external: bool = False


Mount = BindMount | WorkspaceVolumeMount


class Worker(AbstractContextManager[None]):
    """A part of a feature that runs in the supervisor during a run.

    The worker is a context manager. The supervisor enters it before the
    container starts, so the worker can create the source of a bind mount of
    the container. The supervisor exits it after it removed the container.
    The entry raises CommandError when the worker cannot start, and the exit
    raises CommandError or OSError when the stop fails.

    The worker must create its files in the directory that `runtime_dir` of
    the RecipeSpec names. The directory is for this feature alone, and only
    the Unix user of the host can read it. The directory exists when the
    worker starts, and each cleanup of the run removes it, also after a
    supervisor that was killed.

    The worker gives its warnings to `warn` of the RecipeSpec. A worker that
    runs `docker` must run it through `docker_client` of the RecipeSpec.
    """

    @abstractmethod
    def __enter__(self) -> None: ...


@dataclass(frozen=True, kw_only=True)
class ContainerContribution:
    """What a feature adds to the container in a run."""

    env: Mapping[EnvHandle, str] = field(default_factory=dict)
    mounts: tuple[Mount, ...] = ()
    cdi_devices: tuple[CdiDeviceName, ...] = ()
    # The directories that must exist on the host before the container starts.
    host_directories: tuple[Path, ...] = ()
    workers: tuple[Worker, ...] = ()
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))
        volume_names = [
            mount.name for mount in self.mounts if isinstance(mount, WorkspaceVolumeMount)
        ]
        if len(set(volume_names)) != len(volume_names):
            raise ValueError("a contribution mounts 2 volumes of the same name")


class ContainerRecipe(ABC):
    """A recipe of what a feature adds to the container in each run."""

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
    docker_client: DockerClient


class Cleanup(ABC):
    """The part of a feature that stops what the feature leaves on the host after a run.

    The host tools run the part after a run that used the feature. They run
    it after the steps that remove the containers of the run and stop the
    workers of the run, also when such a step failed. So the part can stop
    what a worker of the feature left, and a container or a worker can still
    run when the part runs. The part also runs when the run left nothing.

    A part that runs `docker` must run it through `docker_client` of the
    CleanupSpec.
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
    def window_url(self, endpoint: AppEndpoint) -> str:
        """Returns the URL that the window opens for the app at `endpoint`."""

    @abstractmethod
    def token_url(self, *, endpoint: AppEndpoint, token: str) -> str:
        """Returns the URL that gives `token` to the app at `endpoint`.

        The browser opens the URL once before the window, so that its
        profile keeps the token for the window.
        """

    @abstractmethod
    def find_response_failure(self, *, endpoint: AppEndpoint, token: str) -> str | None:
        """Returns why the app at `endpoint` cannot show the window to a client that has `token`.

        Returns None when the app accepts `token` and can show the window.
        """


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
    def name_effects_by_realm(self) -> Mapping[Realm, NameEffect]:
        """Returns the name effects of the global scoped feature."""
        return self.global_scoped_feature.name_effects_by_realm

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
    def name_effects_by_realm(self) -> Mapping[Realm, NameEffect]:
        """Returns the name effects of the unscoped feature."""
        return self.unscoped_feature.name_effects_by_realm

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

    # TODO: Make a feature get each path of the host of its configuration
    # through a registration that also takes whether a workspace may overlap
    # the path, as EnvReservation does for the names of the environment
    # variables. A feature then cannot leave out a path of this method.
    @abstractmethod
    def paths_that_no_workspace_may_overlap(self) -> tuple[Path, ...]:
        """Returns the paths of the configuration in the global scope that the box must not change.

        A program in the box can write each file of the directory of a
        workspace, so that directory must overlap none of these paths. A
        directory overlaps a path when it is the path, holds the path or is
        inside the path.
        """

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
    def name(self) -> str:
        """Returns the name of the feature, which must be an entry name."""

    @property
    @abstractmethod
    def name_effects_by_realm(self) -> Mapping[Realm, NameEffect]:
        """Returns what a name of the feature does in the settings of each realm.

        The settings of a realm that the mapping lacks cannot name the
        feature. The realm HOST covers every place in trust.yaml that names
        a feature. A feature gives ENABLES to GUEST only when the guest may
        decide whether its workspace has the feature.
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
    features: tuple[FlavorScopedFeature, ...]
    integrations: tuple[Integration, ...] = ()

    def __post_init__(self) -> None:
        features_by_name = {feature.name: feature for feature in self.features}
        if len(features_by_name) != len(self.features):
            raise ValueError("a dependency set has 2 features of the same name")
        # A fixed order keeps the build cache of Docker for the same features,
        # so the order does not depend on the creator of the set.
        object.__setattr__(
            self, "features", tuple(features_by_name[name] for name in sorted(features_by_name))
        )

    @property
    def feature_names(self) -> frozenset[str]:
        return frozenset(feature.name for feature in self.features)

    @property
    def global_scoped_features(self) -> tuple[GlobalScopedFeature, ...]:
        return tuple(feature.global_scoped_feature for feature in self.features)

    @property
    def image_layers(self) -> tuple[ImageLayer, ...]:
        layers = (feature.image_layer() for feature in self.features)
        return tuple(layer for layer in layers if layer is not None)


FeatureFactory = Callable[[EnvReservation], UnscopedFeature]


class UnscopedFeatureRegistry(Mapping[str, UnscopedFeature]):
    @property
    def env_ledger(self) -> Mapping[EnvHandle, EnvEntry]:
        return self._env_ledger

    def __init__(
        self, *, feature_factories: Iterable[FeatureFactory], integrations: Iterable[Integration]
    ) -> None:
        features_by_name: dict[str, UnscopedFeature] = {}
        env_owners: dict[str, str] = {}
        env_ledger: dict[EnvHandle, EnvEntry] = {}
        for factory in feature_factories:
            reservation = EnvReservation()
            feature = factory(reservation)
            if not ENTRY_NAME_RE.fullmatch(feature.name):
                raise ValueError(
                    f"a feature has the name {feature.name!r}. A name must have {ENTRY_NAME_RULE}."
                )
            for handle, env_name in reservation.names_by_handle.items():
                owner = env_owners.setdefault(env_name, feature.name)
                if owner != feature.name:
                    raise ValueError(
                        f"feature {feature.name} reserves {env_name}, which feature {owner}"
                        " reserved"
                    )
                env_ledger[handle] = EnvEntry(feature_name=feature.name, env_name=env_name)
            features_by_name[feature.name] = feature
        self._features_by_name = MappingProxyType(features_by_name)
        self._env_ledger = MappingProxyType(env_ledger)
        integration_list = tuple(integrations)
        for integration in integration_list:
            for name in (integration.source, integration.target):
                if name not in self._features_by_name:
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
        return self._features_by_name[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._features_by_name)

    def __len__(self) -> int:
        return len(self._features_by_name)

    def find_integration(self, *, source: str, target: str) -> Integration | None:
        return self._integrations.get((source, target))

    def find_name_without_integration(self, *, names: Iterable[str], target: str) -> str | None:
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
        return self._unscoped_feature_registry.env_ledger

    def __init__(
        self,
        *,
        unscoped_feature_registry: UnscopedFeatureRegistry,
        configs: Mapping[str, object],
        context: str,
    ) -> None:
        self._unscoped_feature_registry = unscoped_feature_registry
        # Only the names of the registry are read from `configs`, because a
        # user can remove a custom feature from the host and keep its
        # configurations, so that the feature can be added again later.
        self._features_by_name = MappingProxyType(
            {
                name: feature.scope_globally(
                    config=_replace_null_with_empty_mapping(configs.get(name)),
                    context=entry_context(context=context, key=name),
                )
                for name, feature in unscoped_feature_registry.items()
            }
        )

    def __getitem__(self, name: str) -> GlobalScopedFeature:
        return self._features_by_name[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._features_by_name)

    def __len__(self) -> int:
        return len(self._features_by_name)

    def find_integration(self, *, source: str, target: str) -> Integration | None:
        return self._unscoped_feature_registry.find_integration(source=source, target=target)

    def find_app(self, name: str) -> App | None:
        feature = self._features_by_name.get(name)
        return None if feature is None else feature.app()

    def require_app(self, name: str) -> App:
        app = self.find_app(name)
        # Another version of the host tools can have given a name that this
        # version has no app of.
        if app is None:
            raise CommandError(f"the host tools have no app of feature {name}")
        return app

    def find_name_without_integration(self, *, names: Iterable[str], target: str) -> str | None:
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
        self._global_scoped_feature_registry = global_scoped_feature_registry
        # A flavor holds the configuration of each feature, also of a
        # feature that it does not add, because config.yaml can add the
        # feature.
        self._features_by_name = MappingProxyType(
            {
                name: feature.scope_to_flavor(
                    config=_replace_null_with_empty_mapping(configs.get(name)),
                    context=entry_context(context=context, key=name),
                )
                for name, feature in global_scoped_feature_registry.items()
            }
        )

    def __getitem__(self, name: str) -> FlavorScopedFeature:
        return self._features_by_name[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._features_by_name)

    def __len__(self) -> int:
        return len(self._features_by_name)

    def select(
        self, feature_names: Iterable[str], *, integrations: Iterable[Integration] = ()
    ) -> DependencySet:
        return DependencySet(
            features=tuple(self[name] for name in set(feature_names)),
            integrations=tuple(integrations),
        )

    def find_integration(self, *, source: str, target: str) -> Integration | None:
        return self._global_scoped_feature_registry.find_integration(source=source, target=target)
