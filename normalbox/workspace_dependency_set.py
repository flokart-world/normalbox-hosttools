from collections.abc import Iterable

from .feature_selection import check_feature_names, check_initiator
from .features.base import DependencySet
from .flavor import Flavor
from .guest_config import GUEST_CONFIG_FILE_NAME
from .realm import Realm


def resolve_workspace_dependency_set(
    *, flavor: Flavor, requested_names: Iterable[str]
) -> DependencySet:
    flavor_scoped_feature_registry = flavor.flavor_scoped_feature_registry
    requested = frozenset(requested_names)
    requested_context = f"features of {GUEST_CONFIG_FILE_NAME}"
    check_feature_names(
        requested,
        context=requested_context,
        scoped_feature_registry=flavor_scoped_feature_registry,
    )
    # A requested feature is checked also when `flavor` enables it, so that
    # the validity of config.yaml does not depend on the flavor.
    check_initiator(
        Realm.GUEST,
        context=requested_context,
        names=requested,
        scoped_feature_registry=flavor_scoped_feature_registry,
    )
    app_feature = flavor_scoped_feature_registry[flavor.app_name]
    names_by_key = app_feature.integrated_feature_names_by_key()
    integrated_names = frozenset[str]().union(*names_by_key.values())
    integrations = []
    for name in sorted(integrated_names):
        integration = flavor_scoped_feature_registry.find_integration(
            source=name, target=flavor.app_name
        )
        # The parser of the flavor accepts only a name with an integration
        # with the feature of the configuration.
        assert integration is not None
        integrations.append(integration)
    feature_names = frozenset({flavor.app_name}) | flavor.features | integrated_names | requested
    return flavor_scoped_feature_registry.select(feature_names, integrations=integrations)
