#!/usr/bin/python3 -I
# The program runs as root, so it must import only the modules of the
# system.
"""Holds the rules of nftables that limit the destinations of the packets of dockerbot."""

import argparse
import contextlib
import ipaddress
import os
import pwd
import signal
import socket
import subprocess
import sys

USER = "dockerbot"
GETSUBIDS = "/usr/bin/getsubids"
GETSUBIDS_TIMEOUT_IN_SECONDS = 30
TABLE = "inet dockerbot-egress"
# The unit creates the directory with RuntimeDirectory, and only root can
# enter it.
RELOAD_SOCKET_PATH = "/run/dockerbot-egress/reload.sock"
# Each answer to a request for a reload has 1 byte, so that a read returns
# the whole answer.
RELOADED = b"1"
KEPT = b"0"
NON_PUBLIC_IPV4 = (
    "0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12,"
    " 192.0.0.0/24, 192.0.2.0/24, 192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24,"
    " 203.0.113.0/24, 224.0.0.0/3"
)
NON_PUBLIC_IPV6 = "::/3, 4000::/2, 8000::/1, 2001::/23, 2001:db8::/32, 2002::/16, 3fff::/20"


def parse_subordinate_uid_ranges(getsubids_output):
    """Returns the ranges of the subordinate UIDs that the output of getsubids lists.

    Each line of the output has an index, the name of the user, the start of
    a range and the count of its UIDs (getsubids(1)). Raises ValueError for a
    line of another form.
    """
    ranges = []
    for line in getsubids_output.splitlines():
        words = line.split()
        if len(words) != 4 or not (words[2].isdecimal() and words[3].isdecimal()):
            raise ValueError(f"getsubids printed a line without a start and a count: {line}")
        start, count = int(words[2]), int(words[3])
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
        f"    meta skuid {{ {', '.join(uid_elements)} }} jump destinations",
        "  }",
        "}",
    ]
    return "\n".join(lines) + "\n"


_RULESET_READ_ERRORS = (KeyError, OSError, ValueError, subprocess.SubprocessError)


def _read_ruleset():
    uid = str(pwd.getpwnam(USER).pw_uid)
    # getsubids lists the ranges from the source that newuidmap uses, which
    # can be a source other than /etc/subuid (subuid(5)).
    getsubids_output = subprocess.check_output(
        [GETSUBIDS, USER], text=True, timeout=GETSUBIDS_TIMEOUT_IN_SECONDS
    )
    ranges = parse_subordinate_uid_ranges(getsubids_output)
    with open("/etc/resolv.conf") as resolv_conf_file:
        name_servers = parse_name_servers(resolv_conf_file.read())
    return build_ruleset(uid_elements=[uid, *ranges], name_servers=name_servers)


def _notify_ready():
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify_socket:
        notify_socket.sendto(b"READY=1", os.environ["NOTIFY_SOCKET"])


class _LoadError(Exception):
    pass


def _load(nft, commands):
    status, _, nft_error = nft.cmd(commands)
    if status != 0:
        raise _LoadError(nft_error)


def _report_kept_rules(reason):
    print(f"The rules keep their last state: {reason}", file=sys.stderr, flush=True)


def _reload(nft):
    """Replaces the loaded rules, and returns whether the new rules are loaded."""
    # The end of the program would remove the table and stop each DinD, so
    # the program reports an error of the reload and keeps the loaded rules.
    try:
        # The deletion and the new table are 1 command, so that nft applies
        # them in 1 transaction. Between 2 commands, no rule would apply to
        # the packets of dockerbot. nft applies neither of them when it
        # refuses the new table.
        _load(nft, f"delete table {TABLE}\n{_read_ruleset()}")
    except _RULESET_READ_ERRORS as read_error:
        # The message of such an error can lack its cause, which the type
        # of the error names.
        _report_kept_rules(repr(read_error))
        return False
    except _LoadError as load_error:
        # The message of nft has more than 1 line, and repr would join the
        # lines into 1 line.
        _report_kept_rules(str(load_error))
        return False
    return True


def _serve_reloads(nft, reload_socket):
    """Reloads the rules once for each connection to `reload_socket`.

    Sends RELOADED on the connection when the new rules are loaded, and
    KEPT when the loaded rules stay.
    """
    while True:
        connection, _ = reload_socket.accept()
        with connection:
            answer = RELOADED if _reload(nft) else KEPT
            # The requester can have ended, and the reload is complete also
            # then.
            with contextlib.suppress(OSError):
                connection.sendall(answer)


def _request_reload():
    """Asks the running program for a reload, and exits unless the new rules are loaded."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(RELOAD_SOCKET_PATH)
        answer = connection.recv(len(RELOADED))
    if answer == KEPT:
        sys.exit(
            "The rules keep their last state."
            " The running program has reported the error in the journal."
        )
    if answer != RELOADED:
        sys.exit("The running program closed the connection without an answer.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reload",
        action="store_true",
        help="ask the running program to read and load the rules again,"
        " and fail when the loaded rules stay",
    )
    if parser.parse_args().reload:
        _request_reload()
        return
    # The functions above need no nftables, so a machine without the
    # binding can test them.
    import nftables

    # The reload has its own socket, and the default action of SIGHUP would
    # end the program.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    nft = nftables.Nftables()
    try:
        _load(nft, _read_ruleset())
    except _LoadError as load_error:
        sys.exit(str(load_error))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reload_socket:
        reload_socket.bind(RELOAD_SOCKET_PATH)
        reload_socket.listen()
        # A reload can follow the message at once, so the socket listens
        # before the message.
        _notify_ready()
        _serve_reloads(nft, reload_socket)


if __name__ == "__main__":
    main()
