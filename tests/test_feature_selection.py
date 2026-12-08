import unittest

from normalbox.errors import CommandError
from normalbox.feature_selection import check_integrated_feature_names, parse_feature_names
from normalbox.features.base import UnscopedFeatureRegistry
from tests.feature_fixtures import Other, Plain, PlainOther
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
            "unknown name": (["gpu"], "feature 'gpu' in features must be one of: other, plain"),
            "first of the sorted unknown names": (["zz", "gpu"], "feature 'gpu' in features"),
            "not a list": ("plain", "features must be a list"),
            "duplicate": (["plain", "plain"], "features has 'plain' twice"),
        }
        for label, (value, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                parse_feature_names(
                    value, context="features", global_scoped_feature_registry=self.registry
                )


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
            "unknown name": (["gpu"], "feature 'gpu' in features must be one of"),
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
