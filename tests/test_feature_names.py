import unittest

from normalbox.errors import CommandError
from normalbox.feature_names import parse_feature_names, parse_integrated_feature_names
from normalbox.features.base import FeatureRegistry
from tests.feature_fixtures import Other, Plain, PlainOther


class ParseFeatureNamesTest(unittest.TestCase):
    def setUp(self):
        self.registry = FeatureRegistry([Plain(), Other()], [])

    def test_parses_the_names_of_features(self):
        self.assertEqual(
            parse_feature_names("features", ["plain"], feature_registry=self.registry), {"plain"}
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
                parse_feature_names("features", value, feature_registry=self.registry)


class ParseIntegratedFeatureNamesTest(unittest.TestCase):
    def setUp(self):
        self.registry = FeatureRegistry([Plain(), Other()], [PlainOther()])

    def test_parses_the_names_of_features_that_integrate_with_the_target(self):
        self.assertEqual(
            parse_integrated_feature_names(
                "features", ["plain"], target="other", feature_registry=self.registry
            ),
            {"plain"},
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
                parse_integrated_feature_names(
                    "features", value, target="other", feature_registry=self.registry
                )


if __name__ == "__main__":
    unittest.main()
