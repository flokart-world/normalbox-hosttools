"""Resolves the features and the integrations that a run of a workspace depends on."""

from collections.abc import Iterable

from .feature_selection import check_feature_names, check_initiator
from .features.base import DependencySet, FeatureRegistry
from .flavor import Flavor
from .guest_config import GUEST_CONFIG_FILE_NAME
from .realm import Realm


def resolve_dependencies(
    *, flavor: Flavor, requested_names: Iterable[str], feature_registry: FeatureRegistry
) -> DependencySet:
    """Returns the dependencies of a workspace with `flavor`.

    `requested_names` are the names of the features that config.yaml of the
    workspace requests.

    The workspace depends on the following features:
    - The app of `flavor`.
    - The features of `flavor`.
    - The features in the list of integrations in the configuration of the
      app.
    - The features of `requested_names`.

    The workspace depends on the integrations of the features in that list
    of integrations, and on no other integration.

    Raises CommandError when a name in `requested_names` is not in
    `feature_registry`, or names a feature that does not allow the realm
    GUEST to enable it. The error is raised also when `flavor` enables that
    feature, so that the validity of config.yaml does not depend on the
    flavor.
    """
    requested = frozenset(requested_names)
    requested_context = f"features of {GUEST_CONFIG_FILE_NAME}"
    check_feature_names(requested, context=requested_context, feature_registry=feature_registry)
    check_initiator(
        Realm.GUEST,
        context=requested_context,
        names=requested,
        feature_registry=feature_registry,
    )
    names_by_key = feature_registry[flavor.app_name].integrated_feature_names_by_key(
        flavor.configurations
    )
    integrated_names = frozenset[str]().union(*names_by_key.values())
    integrations = []
    for name in sorted(integrated_names):
        integration = feature_registry.find_integration(source=name, target=flavor.app_name)
        # The parser of the flavor accepts only a name with an integration
        # with the feature of the configuration.
        assert integration is not None
        integrations.append(integration)
    feature_names = frozenset({flavor.app_name}) | flavor.features | integrated_names | requested
    return DependencySet(
        registry=feature_registry,
        feature_names=feature_names,
        integrations=tuple(integrations),
    )
