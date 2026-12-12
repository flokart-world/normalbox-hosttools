from collections.abc import Iterable

from .errors import CommandError
from .feature_selection import (
    check_feature_names,
    check_realm_can_name,
    find_requests_without_enabler,
)
from .features.base import DependencySet
from .flavor import Flavor
from .guest_config import GUEST_CONFIG_FILE_NAME
from .realm import Realm
from .trust import TRUST_FILE_NAME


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
    # A feature that the guest cannot name is rejected also when `flavor`
    # enables it, so that config.yaml cannot name such a feature with any
    # flavor.
    check_realm_can_name(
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
    host_names = frozenset({flavor.app_name}) | flavor.features | integrated_names
    requests_without_enabler = find_requests_without_enabler(
        {Realm.HOST: host_names, Realm.GUEST: requested},
        scoped_feature_registry=flavor_scoped_feature_registry,
    )
    places = {Realm.HOST: TRUST_FILE_NAME, Realm.GUEST: GUEST_CONFIG_FILE_NAME}
    errors = []
    for realm, names in requests_without_enabler.items():
        other_places = [place for other, place in places.items() if other is not realm]
        errors.append(
            f"{places[realm]} requests features that {' and '.join(other_places)} does not"
            f" enable: {', '.join(names)}"
        )
    if errors:
        raise CommandError(". ".join(errors))
    feature_names = host_names | requested
    return flavor_scoped_feature_registry.select(feature_names, integrations=integrations)
