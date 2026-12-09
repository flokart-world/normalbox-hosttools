# The app gateway

The app gateway is an HTTP proxy that the supervisor runs on `127.0.0.1`
of the host. normalbox starts each Chrome of the profile of the workspace
with the gateway as its proxy. The gateway has 2 roles:

- It is the path from the window to the app. The box publishes no port
  on the host.
- It refuses each destination that is not the app and not a public
  address. So a connection that Chrome sends to the gateway does not
  reach a service on the loopback interface of the host or in the local
  network.

The gateway limits only the connections that Chrome sends to it. "What
was checked" states how far this was checked.

The gateway is not the proxy of the upstreams. That proxy is a container
that adds the secret of an upstream to a request of the box. See
[trust.md](trust.md).

## Why the gateway exists

An attacker in the box can change the pages of the app, and the pages
run in Chrome on the host. Without the gateway, 2 things follow:

- A page can send requests with `fetch()` and WebSocket to any address
  that the host reaches, such as a service on the loopback interface of
  the host, a forwarded port of another workspace, or a device in the
  local network. The link hook stops only the requests of documents. See
  [link-hook.md](link-hook.md).
- The app needs a port on `127.0.0.1` of the host. "Accepted risks" in
  [design.md](design.md) lists what an attacker can do with a page from
  such a port.

## The address of the app

The app of the workspace `<name>` has the URL `http://<name>.localhost/`.
No name service knows that the name means the box. The gateway connects
port 80 of the name to the port of the app at the address of the box in
the network of the project of Docker Compose. The box runs in the network
namespace of the network holder, so this address is the address of the
network holder. [egress.md](egress.md) describes the network holder.
Docker gives the address when the container starts, so the gateway starts
after the containers.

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

The gateway accepts the 2 forms of a request that a client sends to a
proxy (RFC 9112, section 3.2):

- A request with an `http` URL as its target (absolute-form). The
  gateway sends the request to the destination, and relays the response.
  It relays 1 request on each connection, and then ends the connection.
  The gateway does not pass the field `Proxy-Authenticate` of a response
  on. A response with the status 407 carries a challenge of a proxy in
  this field (RFC 9110, section 15.5.8). The gateway asks for no
  authentication, so only a destination sends the field, and a page of
  the box chooses the destination. The description of the policy
  `AuthServerAllowlist` of Chrome states that Chrome uses the
  credentials of the user of the host for a challenge from a proxy, and
  for a challenge from a server only when the server is permitted.
  "Accepted risks" in [design.md](design.md) names the source, and
  describes the challenges from a server. It was not checked what Chrome
  does with a challenge from a proxy.
- `CONNECT` with a host and a port. The gateway connects to the
  destination, and relays the bytes of both directions. Chrome uses
  `CONNECT` for an `https` URL ("Proxy support in Chrome" of Chromium
  158.0.8127.107,
  https://chromium.googlesource.com/chromium/src/+/refs/tags/158.0.8127.107/net/docs/proxy.md).
  RFC 6455 (section 4.1) states that a client that opens a WebSocket
  through a proxy should ask the proxy for a TCP connection to the
  server, and shows `CONNECT` as the example.

A client that uses the gateway as a web server sends only the path as
the target (origin-form), and the gateway answers 400. So a page in the
default browser cannot reach the app through the port of the gateway.

## The destinations that the gateway connects to

For port 80 of the name of the app, the gateway connects to the box. For
any other destination, the gateway resolves the name on the host, and
connects only to a public address. It connects to the address that it
checked, and does not resolve the name again. So a name service cannot
give a public address for the check and another address for the
connection.

"Public addresses" in [egress.md](egress.md) defines a public address.
The loopback addresses, the private addresses and the link-local
addresses are not public.

So a connection that Chrome sends to the gateway cannot reach a site
that has a private address. normalbox has no setting that allows such a
site. The supervisor warns of each destination that the gateway refuses,
up to a limit for each run, and `status` shows the warnings.

The gateway does not limit the port of a public destination. "Accepted
risks" in [design.md](design.md) states the reason.

## The switches of Chrome

Each Chrome of the profile gets the following switches. That includes the
headless Chrome that gives the token of the app to the profile.

| Switch | Purpose |
|---|---|
| `--proxy-server=http://127.0.0.1:<port>` | Chrome uses the gateway as its proxy. |
| `--proxy-bypass-list=<-loopback>` | Chrome also sends the requests for the names under `localhost` to the gateway. The name of the app is such a name. |
| `--webrtc-ip-handling-policy=disable_non_proxied_udp` | WebRTC sends no UDP packet. An HTTP proxy does not relay UDP. |

## What the gateway does not do

- It does not keep a page on the app. A page of the profile can send a
  request to any public site. The link hook keeps the documents of the
  profile on the app.
- It does not hide the address of the box. Any program in the network
  namespace of the supervisor can connect to that address, as the
  gateway does. "Accepted risks" in [design.md](design.md) describes
  this path.
- It does not carry the forwards of ports and the relays of callbacks.
  They listen on `127.0.0.1` of the host. See [commands.md](commands.md)
  and [link-hook.md](link-hook.md).

## What was checked

The following was checked in a container on Linux with headless Chrome
158.0.8127.107 and `code serve-web` of VS Code 1.149.1. The gateway
connected the name of the app to a port of `127.0.0.1` of that container
in place of a box.

- The headless Chrome that sets the profile up gave the token to the
  app, and a later Chrome of the profile loaded the workbench without
  the token.
- The workbench and the explorer appeared, 2 WebSockets stayed open, and
  the preview of a Markdown file appeared in its webview.
- A `fetch()` of a page that Chrome loaded through the gateway failed
  for a port of `127.0.0.1`, and no request arrived at the port.
- A page asked WebRTC for a STUN server on a UDP port of `127.0.0.1`.
  Without the switch for WebRTC, 1 packet arrived at the port. With the
  switch, none arrived in 8 seconds.

The following was not checked:

- A connection from the supervisor to the address of a box in a network
  of Docker. The tests ran in a container that does not reach such an
  address. A container of the same network got an answer from a program
  in a namespace with the egress limits. See "What was checked" in
  [egress.md](egress.md).
- A window in app mode, and Chrome of Windows on WSL.
- VS Code with extensions.
- Whether Chrome has a way other than WebRTC to connect without the
  proxy.
- Which requests a browser lets a page from the address of the box send
  to the loopback interface of the host and to the local network.
  "Accepted risks" in [design.md](design.md) describes such a page.
