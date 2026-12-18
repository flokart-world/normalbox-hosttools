# The app gateway

The app gateway is the HTTP proxy of each Chrome of the profile of the
workspace. normalbox starts each such Chrome with the gateway as its
proxy. The gateway has 2 roles:

- It is the path from the window to the app. The box publishes no port
  on the host.
- It refuses each destination that is not the app and not a public
  address. So a connection that Chrome sends to the gateway does not
  reach a service on the loopback interface of the host or in the local
  network.

The gateway limits only the connections that Chrome sends to it.

## Why the gateway exists

A program in the box can change the pages of the app, and the pages
run in Chrome on the host. The gateway exists for the following 2
reasons:

- Without the gateway, a page can send requests with `fetch()` and
  WebSocket to any address that the host reaches, such as a service on
  the loopback interface of the host, a forwarded port of another
  workspace, or a device in the local network.
  [The link hook](link-hook.md) stops only the requests of documents.
- The gateway is the path from Chrome to the app, so the box publishes
  no port on the host. Without the gateway, that path would be a port
  that Docker publishes on `127.0.0.1` of the host.
  ["Accepted risks"](design.md#accepted-risks) lists what a program in
  the box can do with a page from such a port.

## The 2 parts of the gateway

- The relay listens on `127.0.0.1` of the host, in the supervisor. It
  forwards the bytes of each connection to the proxy, and it reads and
  writes no HTTP of that connection.
  ["The wait for the link hook"](#the-wait-for-the-link-hook) states
  when it forwards a connection.
  The relay connects to the proxy at the address that the container of
  the proxy has in the network of the project.
  [The design](design.md#assumptions) assumes that a process on the host
  can connect to that address.
- The proxy is Squid in the container of the service
  `reserved_app-gateway-proxy` of the project of Docker Compose. It
  reads HTTP, and it connects to the destinations.
  ["The privileges of the containers"](design.md#the-privileges-of-the-containers)
  lists what the container can do. The image and the configuration of
  Squid are the same for every workspace.

The box cannot connect to the proxy, because the proxy has a private
address, and [the egress limits](egress.md) of the box reject it.

## The address of the app

The app of the workspace `<name>` has the URL `http://<name>.localhost/`.
The proxy connects port 80 of the name to the port of the app at the
address of the box, in the following way:

- The name is a network alias of the network holder in the network of
  the project of Docker Compose. So the DNS server of Docker gives the
  address of the network holder for the name. The box runs in the
  network namespace of the network holder, so this address is the
  address of the box.
  ["How the rules get into a namespace"](egress.md#how-the-rules-get-into-a-namespace)
  describes the network holder.
- A rule of nftables in the network namespace of the proxy sends each
  connection for port 80 of that address to the port of the app.
  ["The rules of the proxy of the app gateway"](egress.md#the-rules-of-the-proxy-of-the-app-gateway)
  describes the rules.

The name is under `localhost` for the following reasons:

- Chrome treats a page of such a name as a secure context, also with
  `http`. The specification of secure contexts lets a browser treat an
  origin whose host ends with `.localhost` as potentially trustworthy
  (W3C, "Secure Contexts", Candidate Recommendation Draft of 2023-11-10,
  section 3.1). `IsOriginPotentiallyTrustworthy()` in
  `net/base/is_potentially_trustworthy.cc` of Chromium 158.0.8127.107
  returns true for such an origin. VS Code uses features that need a
  secure context, such as the clipboard.
- RFC 6761 reserves the names under `localhost` for the loopback
  interface. So a program that does not use the gateway does not reach
  the app by the name.

Each workspace has its own host name for its app, so the app shares its
host name with no other service of the host.

## The requests that the gateway accepts

The proxy accepts the 2 forms of a request that a client sends to a
proxy (RFC 9112, section 3.2):

- A request with an `http` URL as its target (absolute-form). The proxy
  sends the request to the destination, and relays the response. It
  relays 1 request on each connection, and then ends the connection.
  It adds the field `Via` with the name `normalbox` to the request and
  to the response, as RFC 9110 (section 7.6.3) requires of a proxy. So a
  destination of such a request learns that the request passed
  normalbox.
- `CONNECT` with a host and a port. The proxy connects to the
  destination, and relays the bytes of both directions. Chrome uses
  `CONNECT` for an `https` URL ("Proxy support in Chrome" of Chromium
  158.0.8127.107,
  https://chromium.googlesource.com/chromium/src/+/refs/tags/158.0.8127.107/net/docs/proxy.md).
  RFC 6455 (section 4.1) states that a client that opens a WebSocket
  through a proxy should ask the proxy for a TCP connection to the
  server, and shows `CONNECT` as the example.

The proxy answers 403 to a request with a URL of another scheme, such as
`ftp`.

A client that uses the gateway as a web server sends only the path as
the target (origin-form), and the proxy answers 400. So a page in the
default browser cannot reach the app through the port of the gateway.

## The responses that the gateway refuses

The proxy answers 403 in place of a response with the status 407. Such a
response carries a challenge of a proxy (RFC 9110, section 15.5.8). The
gateway asks for no authentication, so only a destination sends this
status, and a page of the box chooses the destination. The description
of the policy `AuthServerAllowlist` of Chrome states that Chrome uses
the credentials of the user of the host for a challenge from a proxy,
and for a challenge from a server only when Chrome permits integrated
authentication with the server.
["Accepted risks"](design.md#accepted-risks) names the source, and
describes the challenges from a server.
Chrome handles a response as a challenge of a proxy only when the status
is 407 (`HttpNetworkTransaction::HandleAuthChallenge` in
`net/http/http_network_transaction.cc` of Chromium 158.0.8127.107).

The check of the status holds only when Chrome reads the same status
that the proxy read. So the proxy must forward only a head that Chrome
reads in the same way as the proxy. For any other head, such as a head
with a line that is not a field, the proxy answers 502, or it forwards a
head that it wrote again in a valid form.

The proxy does not read the bytes of a tunnel, so it refuses no
response in a tunnel.

## The destinations that the gateway connects to

Rules of nftables in the network namespace of the proxy reject each
packet to an address that is not public, except a packet to the port of
the app at the address of the box.
["The rules of the proxy of the app gateway"](egress.md#the-rules-of-the-proxy-of-the-app-gateway)
describes the rules, and
["Public addresses"](egress.md#public-addresses) defines a public
address. The loopback addresses, the private addresses and the
link-local addresses are not public.

The rules apply to each packet that the namespace of the proxy sends.
So they do not depend on how Squid reads a request or resolves a name.
["The rules of the proxy of the app gateway"](egress.md#the-rules-of-the-proxy-of-the-app-gateway)
states the 1 address for which the rules do not give this property.

Squid resolves each name with the DNS server of Docker in its container,
as the box does. ["Names"](egress.md#names) describes that server.

Therefore a connection that Chrome sends to the gateway cannot reach a
site that has a private address. normalbox has no setting that allows
such a site, and it gives no warning of a destination that the rules
reject.

The proxy has only IPv4 in the network of the project, so the gateway
reaches no site that has only IPv6 addresses.

The gateway decides from the address alone. A device in the network of
the host can have a public address, and a firewall between that network
and the Internet does not protect such a device from a page of the app.
The gateway also does not limit the port of a public destination.
["Accepted risks"](design.md#accepted-risks) lists both risks.

## The wait for the link hook

The relay forwards the bytes of a connection only while the link hook
works in each running Chrome that normalbox started for a window.
["While the hook does not work"](link-hook.md#while-the-hook-does-not-work)
lists the cases in which the hook does not work. In any other state,
each new connection waits at the relay. The bytes of each connection
that the relay connected to the proxy earlier also wait, because a page
can use a connection that Chrome opened while the hook worked. When a
wait reaches its time limit, the relay closes the connection and sends
no response, because only the proxy writes HTTP. So no page in the
window tells the cause. normalbox warns of the cause, and does not
repeat the warning until a wait succeeds. The relay forwards a
connection that arrives after the hook starts to work.

The relay also closes a connection when it cannot connect to the proxy,
and normalbox warns of the cause in the same way.

The relay does not close a connection at the time at which the hook
stops working, for the following reasons:

- Each [`open`](commands.md#open) starts a Chrome, also when a Chrome of
  the profile already shows a window. The hook does not work in the
  started Chrome until Chrome accepts the commands of the hook.
- The relay cannot tell which Chrome opened a connection. So during
  that time, the connections of the windows that are already open wait
  too.
- A relay that closes the connections at that time would end the
  connections of those windows, such as a WebSocket of the app, at each
  `open`.

The wait applies to each destination, and not only to the app. A window
without a working hook can open a page of any site, and the gateway is then
the only part of normalbox that can refuse the connection of that page.

## The switches of Chrome

Each Chrome of the profile gets the following switches. That includes the
headless Chrome that gives the token of the app to the profile.

| Switch | Purpose |
|---|---|
| `--proxy-server=http://127.0.0.1:<port>` | Chrome uses the gateway as its proxy. |
| `--proxy-bypass-list=<-loopback>` | Without this switch, Chrome uses no proxy for a name under `localhost`, a loopback address and a link-local address ("Implicit bypass rules" in "Proxy support in Chrome"). The switch removes this exception. So Chrome sends the requests for the name of the app, which is under `localhost`, to the gateway. Chrome also sends the requests for a loopback address and a link-local address to the gateway, and ["The destinations that the gateway connects to"](#the-destinations-that-the-gateway-connects-to) applies to them. |
| `--webrtc-ip-handling-policy=disable_non_proxied_udp` | The switch restricts WebRTC to TCP unless the proxy relays UDP (`third_party/blink/public/common/peerconnection/webrtc_ip_handling_policy.h` of Chromium 158.0.8127.107). The gateway relays no UDP, so WebRTC sends no UDP packet. |

## What the gateway does not do

- It does not keep a page on the app. A page of the profile can send a
  request to any public site. The link hook keeps the documents of the
  profile on the app.
- It does not hide the address of the box. Any program in the network
  namespace of the supervisor can connect to that address.
  ["Accepted risks"](design.md#accepted-risks) describes this path.
