from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import ClassVar


class Integration(ABC):
    """A unit that connects the feature `source` to the feature `target`."""

    @property
    @abstractmethod
    def source(self) -> str: ...

    @property
    @abstractmethod
    def target(self) -> str: ...


# Returns the configuration of a feature that the value describes, and takes
# the context of the value for the errors. Raises CommandError when the value
# is not valid. A parser does not check the names of features in the value.
ConfigurationParser = Callable[[str, object], object]


class Feature(ABC):
    """A unit that the host tools add to a workspace."""

    can_be_app: ClassVar[bool] = False

    @property
    @abstractmethod
    def name(self) -> str: ...

    def configuration_parser(self) -> ConfigurationParser | None:
        """Returns the parser of the configuration, or None when the feature takes none."""
        return None

    def integrated_feature_names_by_key(
        self, configurations: Mapping[str, object]
    ) -> Mapping[str, frozenset[str]]:
        """Returns the names of the integrated features, by the key of the configuration.

        An integrated feature is a feature whose integration with this
        feature applies. `configurations` maps the name of a feature to its
        configuration. The names come from the configuration of this feature.
        """
        return {}


@dataclass(frozen=True)
class DependencySet:
    """The names of a set of features, and integrations between the features."""

    feature_names: frozenset[str]
    integrations: tuple[Integration, ...] = ()


class FeatureRegistry(Mapping[str, Feature]):
    """The features that a host can use by name, and the integrations between them."""

    def __init__(self, features: Iterable[Feature], integrations: Iterable[Integration]) -> None:
        """Raises ValueError when an integration names a feature that is not in `features`."""
        self._by_name = MappingProxyType({feature.name: feature for feature in features})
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

    def __getitem__(self, name: str) -> Feature:
        return self._by_name[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._by_name)

    def __len__(self) -> int:
        return len(self._by_name)

    def find_integration(self, *, source: str, target: str) -> Integration | None:
        """Returns the integration of `source` with `target`, or None when there is none."""
        return self._integrations.get((source, target))

    def find_name_without_integration(self, names: Iterable[str], *, target: str) -> str | None:
        """Returns the first of the sorted `names` without an integration with `target`, or None."""
        for name in sorted(names):
            if self.find_integration(source=name, target=target) is None:
                return name
        return None
