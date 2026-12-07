"""Resolves the set of the features and the integrations that a run of a workspace depends on."""

from collections.abc import Iterable

from .feature_selection import check_feature_names, check_initiator
from .features.base import DependencySet, GlobalScopedFeatureRegistry
from .flavor import Flavor
from .guest_config import GUEST_CONFIG_FILE_NAME
from .realm import Realm


def resolve_workspace_dependency_set(
    *,
    flavor: Flavor,
    requested_names: Iterable[str],
    global_scoped_feature_registry: GlobalScopedFeatureRegistry,
) -> DependencySet:
    """Returns the dependency set of a workspace with `flavor`.

    `requested_names` are the names of the features that config.yaml of the
    workspace requests. The returned set holds features of
    `global_scoped_feature_registry`.

    The workspace depends on the following features:
    - The app of `flavor`.
    - The features of `flavor`.
    - The features in the list of integrations in the configuration of the
      app.
    - The features of `requested_names`.

    The workspace depends on the integrations of the features in that list
    of integrations, and on no other integration.

    Raises CommandError when a name in `requested_names` is not in
    `global_scoped_feature_registry`, or names a feature that does not allow the realm
    GUEST to enable it. The error is raised also when `flavor` enables that
    feature, so that the validity of config.yaml does not depend on the
    flavor.
    """
    requested = frozenset(requested_names)
    requested_context = f"features of {GUEST_CONFIG_FILE_NAME}"
    check_feature_names(
        requested,
        context=requested_context,
        global_scoped_feature_registry=global_scoped_feature_registry,
    )
    check_initiator(
        Realm.GUEST,
        context=requested_context,
        names=requested,
        global_scoped_feature_registry=global_scoped_feature_registry,
    )
    app_feature = global_scoped_feature_registry[flavor.app_name]
    names_by_key = app_feature.integrated_feature_names_by_key(flavor.configurations)
    integrated_names = frozenset[str]().union(*names_by_key.values())
    integrations = []
    for name in sorted(integrated_names):
        integration = global_scoped_feature_registry.find_integration(
            source=name, target=flavor.app_name
        )
        # The parser of the flavor accepts only a name with an integration
        # with the feature of the configuration.
        assert integration is not None
        integrations.append(integration)
    feature_names = frozenset({flavor.app_name}) | flavor.features | integrated_names | requested
    return global_scoped_feature_registry.select(feature_names, integrations=integrations)
