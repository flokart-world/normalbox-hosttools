import unittest

from normalbox import destination_rules
from tests.egress_fixtures import addresses


class BuildRulesTest(unittest.TestCase):
    def test_gives_the_verdict_after_the_accept_rules(self):
        rules = destination_rules.build_rules(
            allowed_addresses=addresses("172.18.0.3", "fd00::3", "172.18.0.4"),
            name_servers=addresses("fe80::1"),
            verdict="drop",
        )
        self.assertEqual(
            rules,
            [
                "ip daddr { 172.18.0.3, 172.18.0.4 } accept",
                "ip6 daddr { fd00::3 } accept",
                "ip6 daddr { fe80::1 } meta l4proto { tcp, udp } th dport 53 accept",
                "icmpv6 type { nd-router-solicit, nd-neighbor-solicit, nd-neighbor-advert } accept",
                "ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16,"
                " 172.16.0.0/12, 192.0.0.0/24, 192.0.2.0/24, 192.168.0.0/16, 198.18.0.0/15,"
                " 198.51.100.0/24, 203.0.113.0/24, 224.0.0.0/3 } drop",
                "ip6 daddr { ::/3, 4000::/2, 8000::/1, 2001::/23, 2001:db8::/32, 2002::/16,"
                " 3fff::/20 } drop",
            ],
        )


if __name__ == "__main__":
    unittest.main()
