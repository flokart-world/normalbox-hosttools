import ipaddress
import unittest

from dind_host import dockerbot_egress
from normalbox.public_addresses import NON_PUBLIC_NETWORKS

_NON_PUBLIC_RULES = (
    "    ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16,"
    " 172.16.0.0/12, 192.0.0.0/24, 192.0.2.0/24, 192.168.0.0/16, 198.18.0.0/15,"
    " 198.51.100.0/24, 203.0.113.0/24, 224.0.0.0/3 } reject with icmpx admin-prohibited\n"
    "    ip6 daddr { ::/3, 4000::/2, 8000::/1, 2001::/23, 2001:db8::/32, 2002::/16,"
    " 3fff::/20 } reject with icmpx admin-prohibited\n"
)


class NonPublicNetworksTest(unittest.TestCase):
    def test_the_networks_are_those_of_normalbox(self):
        texts = f"{dockerbot_egress.NON_PUBLIC_IPV4}, {dockerbot_egress.NON_PUBLIC_IPV6}"
        networks = {ipaddress.ip_network(text) for text in texts.split(", ")}
        self.assertEqual(networks, set(NON_PUBLIC_NETWORKS))


class ParseSubordinateUidRangesTest(unittest.TestCase):
    def test_returns_each_range_of_an_owner(self):
        subuid_text = "alice:100000:65536\ndockerbot:300000:65536\n\n1500:400000:10\n"
        self.assertEqual(
            dockerbot_egress.parse_subordinate_uid_ranges(
                subuid_text, owners=("dockerbot", "1500")
            ),
            ["300000-365535", "400000-400009"],
        )

    def test_refuses_a_line_of_an_owner_with_2_fields(self):
        with self.assertRaisesRegex(
            ValueError, "^/etc/subuid has a line without a start and a count: dockerbot:300000$"
        ):
            dockerbot_egress.parse_subordinate_uid_ranges(
                "dockerbot:300000\n", owners=("dockerbot",)
            )

    def test_refuses_a_count_of_an_owner_that_is_not_a_number(self):
        with self.assertRaisesRegex(
            ValueError,
            "^/etc/subuid has a line without a start and a count: dockerbot:300000:many$",
        ):
            dockerbot_egress.parse_subordinate_uid_ranges(
                "dockerbot:300000:many\n", owners=("dockerbot",)
            )


class ParseNameServersTest(unittest.TestCase):
    def test_returns_the_address_of_each_nameserver_line(self):
        resolv_conf_text = "# comment\nsearch example.com\nnameserver 10.0.0.1\nnameserver ::1\n"
        self.assertEqual(
            dockerbot_egress.parse_name_servers(resolv_conf_text),
            [ipaddress.ip_address("10.0.0.1"), ipaddress.ip_address("::1")],
        )

    def test_drops_the_name_of_an_interface(self):
        self.assertEqual(
            dockerbot_egress.parse_name_servers("nameserver fe80::1%eth0\n"),
            [ipaddress.ip_address("fe80::1")],
        )

    def test_refuses_a_name_server_that_is_not_an_address(self):
        with self.assertRaisesRegex(
            ValueError,
            "^/etc/resolv.conf has a name server that is not an IP address: resolver.example$",
        ):
            dockerbot_egress.parse_name_servers("nameserver resolver.example\n")


class BuildRulesetTest(unittest.TestCase):
    def test_rejects_the_packets_of_the_users_to_the_non_public_networks(self):
        self.assertEqual(
            dockerbot_egress.build_ruleset(uid_elements=["1500", "300000-365535"], name_servers=[]),
            "table inet dockerbot-egress {\n"
            "  flags owner\n"
            "  chain destinations {\n" + _NON_PUBLIC_RULES + "  }\n"
            "  chain output {\n"
            "    type filter hook output priority filter; policy accept;\n"
            "    meta skuid { 1500, 300000-365535 } jump destinations\n"
            "  }\n"
            "}\n",
        )

    def test_accepts_port_53_of_the_name_servers_of_each_family(self):
        name_servers = [ipaddress.ip_address(text) for text in ("10.0.0.1", "fe80::1", "10.0.0.2")]
        self.assertEqual(
            dockerbot_egress.build_ruleset(uid_elements=["1500"], name_servers=name_servers),
            "table inet dockerbot-egress {\n"
            "  flags owner\n"
            "  chain destinations {\n"
            "    ip daddr { 10.0.0.1, 10.0.0.2 } meta l4proto { tcp, udp } th dport 53 accept\n"
            "    ip6 daddr { fe80::1 } meta l4proto { tcp, udp } th dport 53 accept\n"
            + _NON_PUBLIC_RULES
            + "  }\n"
            "  chain output {\n"
            "    type filter hook output priority filter; policy accept;\n"
            "    meta skuid { 1500 } jump destinations\n"
            "  }\n"
            "}\n",
        )


if __name__ == "__main__":
    unittest.main()
