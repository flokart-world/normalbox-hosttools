# The egress limits

The egress limits are rules of nftables that limit the addresses that a
program can send packets to. normalbox loads them into the following
network namespaces:

- The network namespace of the box.
- The network namespace of the container of the builder, which builds
  the image of the workspace. See
  ["Dockerfile"](workspace.md#dockerfile).
- The network namespace of the proxy of the app gateway. See
  [app-gateway.md](app-gateway.md).

## Why the limits exist

The box runs programs that the user does not trust. A program in the
box can write the Dockerfile of the workspace, so the build steps also
run programs that the user does not trust. Without the limits, each of
these programs can connect to each address that the host connects to.
Examples are a device on the LAN, a service of the host that listens on
an address other than loopback, and the metadata service of a cloud
provider.

The proxy of the app gateway connects to the destinations that a page of
the app chooses, and a program in the box can change the pages of the
app. Without the limits, such a page can reach the same addresses
through the proxy.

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
- The definition uses only the address. A device in the network of the
  host can have a public address, and a firewall between that network
  and the Internet does not protect such a device from the box.
  ["Accepted risks"](design.md#accepted-risks) lists this risk.

The sources of the table are the special-purpose address registries of
IANA for
[IPv4](https://www.iana.org/assignments/iana-ipv4-special-registry/) and
for
[IPv6](https://www.iana.org/assignments/iana-ipv6-special-registry/), and
the [IPv6 address space](https://www.iana.org/assignments/ipv6-address-space/)
of IANA. The networks hold a few addresses that the registries mark as
globally reachable, such as `192.0.0.9`. The table lists whole blocks, so
that it stays short.

## The rules of the box

The rules apply to each packet that the IP stack of the namespace sends.
They reject a packet whose destination is not a public address, with the
following exceptions:

- A packet on the loopback interface of the namespace. The DNS server of
  Docker listens there for the box, on `127.0.0.11`. The sidecars also
  connect to the programs in the box there.
- A packet of a connection that another host opened. The proxy of the
  app gateway connects to the app, and the answers go to a private
  address.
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
fit the box, because the proxy of the app gateway connects to the box.

The rules cover the devices that the namespace has when `start` loads
them. A program adds a device to the namespace only with `NET_ADMIN`
there.

## The rules of the proxy of the app gateway

The rules apply to each packet that the IP stack of the namespace of the
proxy sends. They reject a packet whose destination is not a public
address, with the following exceptions:

- A TCP packet to the port of the app at the address of the box.
- A packet on the loopback interface to a name server in
  `/etc/resolv.conf` of the container. The DNS server of Docker listens
  there, on `127.0.0.11`. The rules also accept an ICMP packet on the
  loopback interface, so that Squid learns of a rejected packet without
  a wait. They reject each other packet on the loopback interface,
  because Squid also listens there. The configuration of Squid refuses a
  request for a loopback address, so a request for the address of the
  DNS server depends on that check of Squid.
- A packet of a connection that another host opened. The relay of the
  supervisor connects to the proxy, and the answers go to a private
  address.
- A packet to port 53 of a name server in `/etc/resolv.conf` of the
  container, and the messages of IPv6 that the rules of the box also
  accept.

Another rule in the namespace sends each TCP packet for port 80 of the
address of the box to the port of the app at that address. So the URL of
the app needs no port.

The proxy cannot change the rules, because its container has no
capability.

## How the rules get into a namespace

A program changes the rules of a network namespace only with the
capability `NET_ADMIN` in that namespace. normalbox loads the rules with
`nft` in a container that joins the namespace, runs as root, and has only
this capability. The container ends after the load.

For the box, the steps are as follows:

1. `start` starts the network holder, the proxy of the app gateway and
   the credential proxy. The network holder is the container of the
   service `reserved_network-holder` of the project of Docker Compose.
   It only sleeps, it has no capabilities, and it owns the network
   namespace.
2. `start` loads the rules of the proxy of the app gateway into the
   namespace of that proxy.
3. `start` loads the rules of the box into the namespace of the network
   holder.
4. `start` starts the box in the namespace of the network holder.

So no program of the box runs in the namespace before the rules. When
the rules cannot be loaded, the box does not start.

The proxy of the app gateway runs before its rules are in its namespace.
Until step 2 ends, the proxy connects each client that reaches its
address to any destination. No program that the box controls reaches
that address then. The box has not started, and a Chrome of the profile
reaches the proxy only through the relay of the supervisor, which starts
after step 4.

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
with `NET_ADMIN` has no program of the sidecars.
["The image"](sidecar.md#the-image) describes the image of the sidecars.

A program that the user does not trust cannot remove the rules, for the
following reasons:

- The box has no capability that is outside the list that Docker keeps
  by default. That list does not include `NET_ADMIN` ("Runtime
  privilege and Linux capabilities" in
  https://docs.docker.com/engine/containers/run/).
- A program in the box can create a new user namespace and a new
  network namespace. Its capabilities there apply to the new network
  namespace, and not to the namespace of the box
  (`user_namespaces(7)`).
- The container of the builder has only the capabilities `SETUID` and
  `SETGID`. A build step has its capabilities in the user namespace of
  BuildKit, and they do not apply to the network namespace of the
  container (`user_namespaces(7)`). See
  ["The container"](builder.md#the-container).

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
connect to the address that such a name has. normalbox does not limit
the DNS messages that the DNS server of Docker forwards to the name
servers of the host.

For the option `--dns` of a container, the same page of the Docker
documentation states: "DNS requests will be forwarded from the
container's network namespace". normalbox does not set the option. With
the option, the rules reject the lookups to a server whose address is
not public, and the container resolves no name that the DNS server of
Docker forwards.

The setting `dns` of the daemon of Docker has the same effect on the
box. The source of Docker Engine v29.10.1 shows this as follows:

- `daemon/container_operations.go` gives the servers of the setting to
  a container that has no option `--dns`, in the same way as the
  servers of the option.
- `daemon/libnetwork/internal/resolvconf/resolvconf.go` states for both
  cases: "Addresses supplied as overrides are accessed from the
  container's namespace."

Therefore, when the daemon has the setting `dns` with a server whose
address is not public, the box resolves no name that the DNS server of
Docker forwards. This is a limit of normalbox.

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
  ["The egress limits of `dockerbot`"](dind-host.md#the-egress-limits-of-dockerbot)
  describes the rules that 1 setup of the host loads for this purpose.
  [features/dind.md](features/dind.md) describes the feature.
- The connections of the credential proxy to its upstreams. An upstream
  can have a private address.
- A connection of the profile to a public address through the app
  gateway. The rules of the proxy of the app gateway allow it, as the
  rules of the box allow a connection of the box to a public address.
- A service at a private address that the box needs, such as a Git
  server of the LAN. normalbox has no setting that allows such an
  address.

## Requirements

The kernel of the host must support nftables with the hook `egress` of
the family `netdev`. When `nft` cannot load the rules, `start` fails.
