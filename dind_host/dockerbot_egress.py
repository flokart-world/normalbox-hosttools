#!/usr/bin/python3 -I
# The program runs as root, so it must import only the modules of the
# system.
"""Holds the rules of nftables that limit the destinations of the packets of dockerbot."""

import ipaddress
import os
import pwd
import socket
import sys
import time

USER = "dockerbot"
TABLE = "inet dockerbot-egress"
NON_PUBLIC_IPV4 = (
    "0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12,"
    " 192.0.0.0/24, 192.0.2.0/24, 192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24,"
    " 203.0.113.0/24, 224.0.0.0/3"
)
NON_PUBLIC_IPV6 = "::/3, 4000::/2, 8000::/1, 2001::/23, 2001:db8::/32, 2002::/16, 3fff::/20"
POLL_INTERVAL_IN_SECONDS = 5


def parse_subordinate_uid_ranges(subuid_text, *, owners):
    """Returns the ranges of the subordinate UIDs that `subuid_text` gives to `owners`.

    `subuid_text` is the text of /etc/subuid, which names an owner by its
    name or by its UID. Raises ValueError for a line of an owner that does
    not have a start and a count.
    """
    ranges = []
    for line in subuid_text.splitlines():
        fields = line.strip().split(":")
        if fields[0] in owners:
            # A line of an owner that the program cannot read is an error,
            # because the rules would not select the UIDs of the line.
            if len(fields) != 3 or not (fields[1].isdecimal() and fields[2].isdecimal()):
                raise ValueError(f"/etc/subuid has a line without a start and a count: {line}")
            start, count = int(fields[1]), int(fields[2])
            ranges.append(f"{start}-{start + count - 1}")
    return ranges


def parse_name_servers(resolv_conf_text):
    """Returns the addresses of the `nameserver` lines of the text of a resolv.conf file.

    Raises ValueError for a line whose value is not an IP address.
    """
    name_servers = []
    for line in resolv_conf_text.splitlines():
        words = line.split()
        if len(words) >= 2 and words[0] == "nameserver":
            # A link-local IPv6 address can end with the name of an
            # interface, as in fe80::1%eth0 (RFC 4007, section 11). The
            # destination address of a packet does not carry the name, so the
            # rule gets the address without the name.
            try:
                name_servers.append(ipaddress.ip_address(words[1].partition("%")[0]))
            except ValueError:
                raise ValueError(
                    f"/etc/resolv.conf has a name server that is not an IP address: {words[1]}"
                ) from None
    return name_servers


def _build_name_server_rules(name_servers):
    rules = []
    for version, family in ((4, "ip"), (6, "ip6")):
        addresses = [str(server) for server in name_servers if server.version == version]
        if addresses:
            destination = f"{family} daddr {{ {', '.join(addresses)} }}"
            rules.append(f"{destination} meta l4proto {{ tcp, udp }} th dport 53 accept")
    return rules


def build_ruleset(*, uid_elements, name_servers):
    """Returns the table that rejects each packet of a user to an address that is not public.

    `uid_elements` are the UIDs and the ranges of UIDs of the users, as the
    elements of a set of nftables. The table accepts a packet to port 53 of
    each of `name_servers`.
    """
    rules = [
        *_build_name_server_rules(name_servers),
        # A program of dockerbot on the host gets an error, and does not
        # wait for a timeout.
        f"ip daddr {{ {NON_PUBLIC_IPV4} }} reject with icmpx admin-prohibited",
        f"ip6 daddr {{ {NON_PUBLIC_IPV6} }} reject with icmpx admin-prohibited",
    ]
    lines = [
        f"table {TABLE} {{",
        "  flags owner",
        "  chain destinations {",
        *(f"    {rule}" for rule in rules),
        "  }",
        "  chain output {",
        "    type filter hook output priority filter; policy accept;",
        # A packet that the kernel sends without a socket has no user, and
        # must pass. So the rule selects the users, and does not exclude the
        # other users.
        f"    meta skuid {{ {', '.join(uid_elements)} }} jump destinations",
        "  }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def _read_ruleset():
    uid = str(pwd.getpwnam(USER).pw_uid)
    with open("/etc/subuid") as subuid_file:
        ranges = parse_subordinate_uid_ranges(subuid_file.read(), owners=(USER, uid))
    with open("/etc/resolv.conf") as resolv_conf_file:
        name_servers = parse_name_servers(resolv_conf_file.read())
    return build_ruleset(uid_elements=[uid, *ranges], name_servers=name_servers)


def _notify_ready():
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify_socket:
        notify_socket.sendto(b"READY=1", os.environ["NOTIFY_SOCKET"])


def main():
    # The functions above need no nftables, so a machine without the
    # binding can test them.
    import nftables

    nft = nftables.Nftables()
    loaded_ruleset = None
    reported_error = None
    while True:
        try:
            ruleset = _read_ruleset()
        except (OSError, ValueError) as read_error:
            if loaded_ruleset is None:
                raise
            # A program can read a file while another program writes it.
            if repr(read_error) != reported_error:
                reported_error = repr(read_error)
                print(
                    f"The rules keep their last state: {reported_error}",
                    file=sys.stderr,
                    flush=True,
                )
        else:
            reported_error = None
            if ruleset != loaded_ruleset:
                # nft replaces the table in 1 transaction, so the packets of
                # dockerbot always pass a complete set of rules.
                delete_old_table = "" if loaded_ruleset is None else f"delete table {TABLE}\n"
                status, _, nft_error = nft.cmd(delete_old_table + ruleset)
                if status != 0:
                    sys.exit(nft_error)
                if loaded_ruleset is None:
                    _notify_ready()
                loaded_ruleset = ruleset
        time.sleep(POLL_INTERVAL_IN_SECONDS)


if __name__ == "__main__":
    main()
