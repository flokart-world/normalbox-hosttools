import unittest

from normalbox import nftables


class FormatTableTest(unittest.TestCase):
    def test_a_table_has_1_chain_with_the_rules(self):
        self.assertEqual(
            nftables.format_table(family="inet", hook="output", rules=["accept", "drop"]),
            "table inet normalbox {\n"
            "  chain egress {\n"
            "    type filter hook output priority filter; policy accept;\n"
            "    accept\n"
            "    drop\n"
            "  }\n"
            "}\n",
        )

    def test_a_chain_names_the_devices_of_its_hook(self):
        table = nftables.format_table(
            family="netdev", hook="egress", devices=["eth0", "eth1"], rules=[]
        )
        self.assertIn(
            '    type filter hook egress devices = { "eth0", "eth1" } priority filter;'
            " policy accept;\n",
            table,
        )


if __name__ == "__main__":
    unittest.main()
