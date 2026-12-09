"""Sends 1 UDP packet in an Ethernet frame from a packet socket."""

import argparse
import socket
import struct

# SOL_PACKET of <bits/socket.h> of glibc and PACKET_QDISC_BYPASS of
# <linux/if_packet.h>. packet(7) describes the option.
_SOL_PACKET = 263
_PACKET_QDISC_BYPASS = 20
# The position of the hardware address in the address of a packet socket
# (https://docs.python.org/3/library/socket.html#socket-families, AF_PACKET).
_HARDWARE_ADDRESS_INDEX = 4
_DEVICE = "eth0"
# The EtherType of IPv4 (https://www.iana.org/assignments/ieee-802-numbers/).
_ETHERTYPE_IPV4 = b"\x08\x00"
# The fields of the IPv4 header (RFC 791, section 3.1).
_IPV4_HEADER_FORMAT = "!BBHHHBBH4s4s"
_IPV4_HEADER_SIZE_IN_BYTES = 20
_IPV4_VERSION_AND_HEADER_SIZE_IN_WORDS = 0x45
_IPV4_TYPE_OF_SERVICE = 0
_IPV4_IDENTIFICATION = 1
_IPV4_FLAGS_AND_FRAGMENT_OFFSET = 0
_IPV4_TIME_TO_LIVE = 64
# The fields of the UDP header (RFC 768). The checksum 0 means that the
# packet has none.
_UDP_HEADER_FORMAT = "!HHHH"
_UDP_HEADER_SIZE_IN_BYTES = 8
_UDP_NO_CHECKSUM = 0
_SOURCE_PORT = 40000


def _checksum(header: bytes) -> int:
    """Returns the header checksum of RFC 791 for `header`, whose checksum field is 0."""
    total = sum(struct.unpack(f"!{len(header) // 2}H", header))
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return ~total & 0xFFFF


def _ipv4_header(*, source: str, destination: str, payload_size: int, checksum: int) -> bytes:
    return struct.pack(
        _IPV4_HEADER_FORMAT,
        _IPV4_VERSION_AND_HEADER_SIZE_IN_WORDS,
        _IPV4_TYPE_OF_SERVICE,
        _IPV4_HEADER_SIZE_IN_BYTES + payload_size,
        _IPV4_IDENTIFICATION,
        _IPV4_FLAGS_AND_FRAGMENT_OFFSET,
        _IPV4_TIME_TO_LIVE,
        socket.IPPROTO_UDP,
        checksum,
        socket.inet_aton(source),
        socket.inet_aton(destination),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--destination-mac", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--payload", required=True)
    parser.add_argument(
        "--bypass-qdisc",
        action="store_true",
        help="send the frame without the queue of the device",
    )
    arguments = parser.parse_args()
    payload = f"{arguments.payload}\n".encode()
    packet_socket = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
    if arguments.bypass_qdisc:
        packet_socket.setsockopt(_SOL_PACKET, _PACKET_QDISC_BYPASS, 1)
    packet_socket.bind((_DEVICE, 0))
    source_mac = packet_socket.getsockname()[_HARDWARE_ADDRESS_INDEX]
    udp_header = struct.pack(
        _UDP_HEADER_FORMAT,
        _SOURCE_PORT,
        arguments.port,
        _UDP_HEADER_SIZE_IN_BYTES + len(payload),
        _UDP_NO_CHECKSUM,
    )
    udp = udp_header + payload
    unchanged_fields = {
        "source": arguments.source,
        "destination": arguments.destination,
        "payload_size": len(udp),
    }
    ip_header = _ipv4_header(
        **unchanged_fields, checksum=_checksum(_ipv4_header(**unchanged_fields, checksum=0))
    )
    destination_mac_bytes = bytes.fromhex(arguments.destination_mac.replace(":", ""))
    packet_socket.send(destination_mac_bytes + source_mac + _ETHERTYPE_IPV4 + ip_header + udp)


if __name__ == "__main__":
    main()
