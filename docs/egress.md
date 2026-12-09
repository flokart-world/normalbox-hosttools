# The egress limits

The egress limits are rules of nftables that limit the addresses that a
program can send packets to. normalbox loads them into the following
network namespaces:

- The network namespace of the box.
- The network namespace of the container of the builder, which builds
  the image of the workspace. See "Dockerfile" in
  [workspace.md](workspace.md).

## Why the limits exist

An attacker in the box controls the programs of the box, and can write
the Dockerfile of the workspace. Without the limits, such a program
connects to each address that the host connects to. Examples are a
device on the LAN, a service of the host that listens on an address
other than loopback, and the metadata service of a cloud provider.

## Public addresses

An address is public when it is outside all of the following networks:

| Network | Use |
|---|---|
| `0.0.0.0/8` | The hosts of this network. |
| `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16` | The private addresses. |
| `100.64.0.0/10` | The shared address space of carrier-grade NAT. |
| `127.0.0.0/8` | The loopback addresses. |
| `169.254.0.0/16` | The link-local addresses. |
| `192.0.0.0/24`, `192.0.2.0/24`, `198.18.0.0/15`, `198.51.100.0/24`, `203.0.113.0/24` | Protocol assignments, documentation and benchmarks. |
| `224.0.0.0/3` | The multicast addresses, the reserved addresses and the broadcast address. |
| Each IPv6 address outside `2000::/3` | The addresses that are not global unicast addresses. |
| `2001::/23`, `2001:db8::/32`, `2002::/16`, `3fff::/20` | Protocol assignments, documentation and 6to4. |

The following notes apply to the table:

- The metadata service of a cloud provider has a link-local address.
- IANA assigns global unicast addresses only from `2000::/3`. The IPv6
  addresses outside it include the loopback address, the IPv4-mapped
  addresses, `64:ff9b::/96`, the unique local addresses, the link-local
  addresses and the multicast addresses.
- An address of `64:ff9b::/96` holds an IPv4 address, which could be a
  private one.

The sources of the table are the special-purpose address registries of
IANA for
[IPv4](https://www.iana.org/assignments/iana-ipv4-special-registry/) and
for
[IPv6](https://www.iana.org/assignments/iana-ipv6-special-registry/), and
the [IPv6 address space](https://www.iana.org/assignments/ipv6-address-space/)
of IANA. The networks hold a few addresses that the registries mark as
globally reachable, such as `192.0.0.9`. The table lists whole blocks, so
that it stays short.

The app gateway uses the same definition for the destinations of the
profile. See [app-gateway.md](app-gateway.md).

## The rules of the box

The rules apply to each packet that the IP stack of the namespace sends.
They reject a packet whose destination is not a public address, with the
following exceptions:

- A packet on the loopback interface of the namespace. The DNS server of
  Docker listens there for the box, on `127.0.0.11`. The sidecars also
  connect to the programs in the box there.
- A packet of a connection that another host opened. The app gateway
  connects to the app, and the answers go to a private address.
- A packet to the address of the credential proxy.
- A packet to port 53 of a name server in `/etc/resolv.conf` of the
  container. In a network of a project of Docker Compose, that server
  is the DNS server of Docker.
- The messages with which a host finds its neighbors and its routers on
  an IPv6 link (RFC 4861).

The rules do not limit the port or the protocol of a packet to a public
address.

A packet socket sends a frame without the IP stack, so these rules do
not apply to it. A program needs the capability `NET_RAW` in the
namespace for a packet socket (`packet(7)`). So the box runs without
`NET_RAW`. A program in the box therefore cannot open a raw socket or a
packet socket in the namespace of the box, which programs such as
`tcpdump` need.

## The rules of the builder

The rules of the builder apply to each frame that leaves through a
network device of the namespace, in the hook `egress` of the family
`netdev` of nftables. So they also apply to a frame from a packet
socket, and they do not depend on the capabilities of a build step. They
drop a frame with a packet whose destination is not a public address,
with the following exceptions:

- A packet to port 53 of a name server in `/etc/resolv.conf` of the
  container.
- The messages of IPv6 that the rules of the box also accept.

These rules cannot tell the answer of a connection that another host
opened from a new connection, because Linux tracks connections only for
a rule of the families `ip`, `ip6`, `inet` and `bridge`
(`nf_ct_netns_get()` in `net/netfilter/nf_conntrack_proto.c` of Linux
6.18), and these rules are of the family `netdev`. They fit the builder,
because no host connects to the builder over the network. They do not
fit the box, because the app gateway connects to the box.

The rules cover the devices that the namespace has when `start` loads
them. A program adds a device to the namespace only with `NET_ADMIN`
there.

## How the rules get into a namespace

A program changes the rules of a network namespace only with the
capability `NET_ADMIN` in that namespace. normalbox loads the rules with
`nft` in a container that joins the namespace, runs as root, and has only
this capability. The container ends after the load.

For the box, the steps are as follows:

1. `start` starts the network holder and the credential proxy. The
   network holder is the container of the service `network-holder` of the
   project of Docker Compose. It only sleeps, it has no capabilities, and
   it owns the network namespace.
2. `start` loads the rules into the namespace of the network holder.
3. `start` starts the box in the namespace of the network holder.

So no program of the box runs in the namespace before the rules. When
the rules cannot be loaded, the box does not start.

For the builder, `start` starts the container of the builder, loads the
rules, and then runs the build. When the rules cannot be loaded, the
build does not run.

The network holder and the container that loads the rules run the
`normalbox-egress` image, which every workspace shares. The image is the
`alpine:3` image with the package `nftables` of Alpine Linux. Each
`start` builds it first, and the build pulls the newest `alpine:3` image.
So `start` fails when the registry cannot be reached. A build reuses its
cache until the `alpine:3` image changes, and `--rebuild` builds the
image without the cache. The sidecars run another image, so a container
with `NET_ADMIN` has no program of the sidecars. [sidecar.md](sidecar.md)
describes the image of the sidecars.

An attacker cannot remove the rules, for the following reasons:

- The box runs with the capabilities that Docker keeps by default,
  without `NET_RAW`. That list does not include `NET_ADMIN` ("Runtime
  privilege and Linux capabilities" in
  https://docs.docker.com/engine/containers/run/).
- A program in the box can create a user namespace and a network
  namespace of its own. Its capabilities there apply to the new network
  namespace, and not to the namespace of the box
  (`user_namespaces(7)`).
- The container of the builder has only the capabilities `SETUID` and
  `SETGID`. A build step has its capabilities in the user namespace of
  BuildKit, and they do not apply to the network namespace of the
  container (`user_namespaces(7)`). See [builder.md](builder.md).

## Names

The box asks the DNS server of Docker for each name. The Docker
documentation states: "The embedded DNS server forwards external DNS
lookups to the DNS servers configured on the host."
(https://docs.docker.com/engine/network/#dns-services). The release notes
of Docker Engine 28.0.0 state: "DNS nameservers read from the host's
`/etc/resolv.conf` are now always accessed from the host's network
namespace." (https://docs.docker.com/engine/release-notes/28/). So the
rules do not apply to these lookups, and the box resolves each name that
the host resolves, including a name of the LAN. The box still cannot
connect to the address that such a name has.

For the option `--dns` of a container, the same page of the Docker
documentation states: "DNS requests will be forwarded from the
container's network namespace". normalbox does not set the option. With
the option, the rules reject the lookups to a server whose address is
not public, and the container resolves no name. It was not checked
whether the setting `dns` of the configuration of the daemon has the
same effect on the box.

A container on the default bridge network gets a copy of the
`/etc/resolv.conf` of the host, as the same page states. The container of
the builder is on that network, so the rules accept port 53 of the name
servers of that file. A build step can therefore send any packet to
port 53 of these servers.

## What the limits do not cover

- The containers on the DinD of a workspace with the feature `dind`. A
  program in the box starts such a container through the socket of the
  DinD, and the packets of the container do not pass the namespace of
  the box. The setup of the host decides what such a container reaches.
  The setup of [dind-host.md](dind-host.md) loads rules on the host for
  this purpose, and states what was checked.
  [features/dind.md](features/dind.md) describes the feature.
- The connections of the credential proxy to its upstreams. An upstream
  can have a private address.
- The connections that the app gateway opens for the profile. The
  gateway checks their destinations itself.
- A service at a private address that the box needs, such as a Git
  server of the LAN. normalbox has no setting that allows such an
  address.

## Requirements

The kernel of the host must support nftables with the hook `egress` of
the family `netdev`. When `nft` cannot load the rules, `start` fails.

## What was checked

The following was checked with Docker Engine 29.10.1, Docker Buildx
v0.39.1, BuildKit v0.35.1 and nftables 1.1.6 and 1.1.7 on Linux
6.18.58.1-microsoft-standard-WSL2.

With the rules of the box:

- A program in the namespace of the network holder connected to a public
  site and to an allowed address of the network of Docker, and could not
  send a UDP packet to another container of that network.
- A TCP connect and a UDP send to a rejected address failed in less than
  1 second.
- A program on another container got an answer from a program that
  listens in the namespace.
- Root with the default capabilities of Docker in the namespace could
  not list, flush or delete the rules.
- `nft` of nftables 1.1.7 refused a rule with the address `fe80::1%eth0`
  with a syntax error, and loaded the rule with `fe80::1`. So a rule for
  a name server gets the address without the name of the interface.
- With `NET_RAW`, a frame from a packet socket reached another container
  of the network. Without `NET_RAW`, the program could not open the
  packet socket.
- The start of the box of a project of Docker Compose did not replace
  the network holder that had the rules, and the box reached a container
  at an allowed address by its name.
- A lookup of a public name succeeded in the box when Docker had read the
  name servers from the host, and failed when the container had a private
  server from `--dns`.

With the rules of the builder:

- A build step could not connect to another container of the default
  bridge network, and connected to a public site. The step had the
  address of the container of the builder, and BuildKit reported `host`
  as the network of its worker.
- In a namespace with these rules, a UDP packet and a frame from a
  packet socket did not reach another container of the network. The
  result was the same when the packet socket sent the frame without the
  queue of the device (`PACKET_QDISC_BYPASS`).

The following was not checked:

- A network of Docker with IPv6. The rules for IPv6 were loaded, but no
  packet was sent over IPv6.
- A kernel without nftables, or without the hook `egress`.
- `ping` in a box without `NET_RAW` on a rootful daemon.
