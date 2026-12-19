import unittest

from normalbox.errors import CommandError
from normalbox.feature_selection import (
    check_integrated_feature_names,
    check_realm_can_name,
    find_requests_without_enabler,
    parse_feature_names,
)
from normalbox.features.base import UnscopedFeatureRegistry
from normalbox.realm import Realm
from tests.feature_fixtures import GuestRequests, HostOnly, Other, Plain, PlainOther
from tests.trust_fixtures import scope_registry_globally


class ParseFeatureNamesTest(unittest.TestCase):
    def setUp(self):
        self.registry = scope_registry_globally(
            UnscopedFeatureRegistry(feature_factories=[Plain, Other], integrations=[])
        )

    def test_parses_the_names_of_features(self):
        self.assertEqual(
            parse_feature_names(
                ["plain"], context="features", global_scoped_feature_registry=self.registry
            ),
            {"plain"},
        )

    def test_rejects_invalid_names(self):
        cases = {
            "unknown name": (
                ["unknown"],
                "feature 'unknown' in features must be one of: other, plain",
            ),
            "first of the sorted unknown names": (
                ["zz", "unknown"],
                "feature 'unknown' in features",
            ),
            "not a list": ("plain", "features must be a list"),
            "duplicate": (["plain", "plain"], "features has 'plain' twice"),
        }
        for label, (value, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                parse_feature_names(
                    value, context="features", global_scoped_feature_registry=self.registry
                )


class NameEffectTest(unittest.TestCase):
    def setUp(self):
        self.registry = scope_registry_globally(
            UnscopedFeatureRegistry(
                feature_factories=[HostOnly, GuestRequests, Plain], integrations=[]
            )
        )

    def check_guest_can_name(self, names):
        check_realm_can_name(
            Realm.GUEST, context="features", names=names, scoped_feature_registry=self.registry
        )

    def find(self, *, host, guest):
        return find_requests_without_enabler(
            {Realm.HOST: host, Realm.GUEST: guest}, scoped_feature_registry=self.registry
        )

    def test_a_realm_can_name_a_feature_that_it_enables_or_requests(self):
        self.check_guest_can_name({"plain", "guest-requests"})

    def test_a_realm_cannot_name_a_feature_without_an_effect_for_it(self):
        with self.assertRaisesRegex(
            CommandError, "^feature 'host-only' in features cannot be enabled by the guest$"
        ):
            self.check_guest_can_name({"plain", "host-only"})

    def test_a_request_needs_a_realm_that_enables_the_feature(self):
        self.assertEqual(self.find(host={"guest-requests"}, guest={"guest-requests"}), {})
        self.assertEqual(
            self.find(host={"plain"}, guest={"guest-requests"}),
            {Realm.GUEST: ["guest-requests"]},
        )

    def test_a_feature_that_a_realm_enables_needs_no_other_realm(self):
        self.assertEqual(self.find(host={"host-only", "guest-requests"}, guest={"plain"}), {})


class CheckIntegratedFeatureNamesTest(unittest.TestCase):
    def setUp(self):
        self.registry = scope_registry_globally(
            UnscopedFeatureRegistry(feature_factories=[Plain, Other], integrations=[PlainOther()])
        )

    def test_accepts_the_names_of_features_that_integrate_with_the_target(self):
        check_integrated_feature_names(
            ["plain"],
            context="features",
            target="other",
            global_scoped_feature_registry=self.registry,
        )

    def test_rejects_an_unknown_name_and_a_name_without_an_integration(self):
        cases = {
            "unknown name": (["unknown"], "feature 'unknown' in features must be one of"),
            "no integration": (
                ["other"],
                "feature 'other' in features has no integration with feature other",
            ),
        }
        for label, (value, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                check_integrated_feature_names(
                    value,
                    context="features",
                    target="other",
                    global_scoped_feature_registry=self.registry,
                )


if __name__ == "__main__":
    unittest.main()
