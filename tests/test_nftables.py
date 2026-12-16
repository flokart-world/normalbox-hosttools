import ipaddress
import unittest

from normalbox import nftables
from normalbox.nftables import DestinationPortTranslation


class FormatTest(unittest.TestCase):
    def test_a_filter_chain_has_the_rules_in_its_hook(self):
        self.assertEqual(
            nftables.format_filter_chain(name="egress", hook="output", rules=["accept", "drop"]),
            "  chain egress {\n"
            "    type filter hook output priority filter; policy accept;\n"
            "    accept\n"
            "    drop\n"
            "  }\n",
        )

    def test_a_filter_chain_names_the_devices_of_its_hook(self):
        chain = nftables.format_filter_chain(
            name="egress", hook="egress", devices=["eth0", "eth1"], rules=[]
        )
        self.assertIn(
            '    type filter hook egress devices = { "eth0", "eth1" } priority filter;'
            " policy accept;\n",
            chain,
        )

    def test_a_destination_port_translation_chain_sends_the_port_to_the_target_port_of_the_address(
        self,
    ):
        self.assertEqual(
            nftables.format_destination_port_translation_chain(
                name="translation",
                translation=DestinationPortTranslation(
                    address=ipaddress.IPv4Address("172.18.0.2"), requested_port=80, target_port=8000
                ),
            ),
            "  chain translation {\n"
            "    type nat hook output priority dstnat; policy accept;\n"
            "    ip daddr 172.18.0.2 tcp dport 80 dnat ip to 172.18.0.2:8000\n"
            "  }\n",
        )

    def test_a_table_holds_its_chains(self):
        self.assertEqual(
            nftables.format_table(
                family="inet", chains=["  chain a {\n  }\n", "  chain b {\n  }\n"]
            ),
            "table inet normalbox {\n  chain a {\n  }\n  chain b {\n  }\n}\n",
        )


if __name__ == "__main__":
    unittest.main()
