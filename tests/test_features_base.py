import unittest

from normalbox.features.base import FeatureRegistry
from tests.feature_fixtures import Other, Plain, PlainOther


class FeatureTest(unittest.TestCase):
    def test_a_feature_takes_no_integration_by_default(self):
        self.assertEqual(Plain().integrated_feature_names({"plain": object()}), frozenset())


class FeatureRegistryTest(unittest.TestCase):
    def setUp(self):
        self.plain = Plain()
        self.integration = PlainOther()
        self.registry = FeatureRegistry([self.plain, Other()], [self.integration])

    def test_finds_a_feature_by_its_name(self):
        self.assertIs(self.registry["plain"], self.plain)
        self.assertEqual(set(self.registry), {"plain", "other"})

    def test_finds_an_integration_by_its_source_and_target(self):
        self.assertIs(
            self.registry.find_integration(source="plain", target="other"), self.integration
        )
        self.assertIsNone(self.registry.find_integration(source="other", target="plain"))

    def test_finds_a_name_without_an_integration_with_a_target(self):
        self.assertIsNone(self.registry.find_name_without_integration(["plain"], target="other"))
        self.assertEqual(
            self.registry.find_name_without_integration(["plain", "other"], target="plain"),
            "other",
        )

    def test_rejects_an_integration_with_an_unknown_feature(self):
        with self.assertRaisesRegex(ValueError, "names the unknown feature other"):
            FeatureRegistry([self.plain], [self.integration])


if __name__ == "__main__":
    unittest.main()
