# The sidecars

A sidecar is a container of the `normalbox-sidecar` image that joins the
network namespace of the box. The following relays on the host reach a
port on `127.0.0.1` of the box through a sidecar:

- A forward that `forward` creates. See ["forward"](commands.md#forward).
- The relay of a callback. See
  ["Callbacks of sign-ins"](link-hook.md#callbacks-of-sign-ins).

## The image

`normalbox/sidecar_image/image/Dockerfile` defines the image, and every
workspace shares it. A run builds the image at the first of the following
times:

- Before the containers start, when `trust.yaml` grants a callback site
  to the workspace.
- At the first create of a forward in the run. The build can take
  minutes, and `forward` waits for it.

The build pulls the newest `alpine:3` image, and installs packages of
Alpine Linux. A build reuses its cache until the `alpine:3` image changes,
so the packages are those of the last build that did not reuse the cache.
`--rebuild` builds the image without the cache, and so installs the newest
packages.

## The program that connects a sidecar to the box

The program in a sidecar carries the data of 1 connection. It sends what
it reads from its standard input to the port of the box, and writes what
the box answers to its standard output. The relays need the program to do
all of the following:

- When its input ends, it shuts down its side of the connection to the box,
  and still copies the answer of the box. A client can end its request and
  then wait for the answer.
- When the box shuts down its side of the connection, the program ends. A
  sidecar that stays after its connection holds a process and a container.
- It runs as `nobody`, without capabilities, on a read-only root file
  system.

The choice rests on what the manual of each program promises, and not on
how a version behaved in a test.

### Ncat

The manual of Ncat 7.99 (https://nmap.org/book/ncat-man.html) promises both
behaviors as the defaults that an option turns off:

- `--no-shutdown`: "If this option is passed, Ncat will not invoke shutdown
  on a socket after seeing EOF on stdin." Without the option, Ncat shuts
  down its side of the connection when its input ends.
- `-k` in connect mode: "when the remote end of a TCP connection shuts down
  its side of the connection, Ncat will keep running and sending any
  available data. This was the default behavior in Ncat 7.95 and earlier,
  but it was changed to better align with existing netcat
  implementations." Without the option, Ncat 7.96 and later stop when the
  box shuts down its side.

The second behavior is a change of Nmap 7.96. Its entry in the changelog
(https://nmap.org/changelog.html) reads: "Ncat in connect mode no longer
defaults to half-closed TCP connections. This makes it more compatible with
other netcats. The -k option will enable the old behavior."

So the image of the sidecars installs `ncat` from the package `nmap-ncat`
of Alpine Linux, and runs it without these options. The build requires
`nmap-ncat>=7.96`, so that it fails when the package repository has only a
version that does not make these promises. The constraint compares the
version of Nmap, because `pkgver` "Specifies the version of the software
being packaged" (`APKBUILD(5)` of abuild 3.17.0). `apk-world(5)` of
apk-tools 3.0.9 defines the operator `>=`.

### Programs that are not used

- `nc` of BusyBox 1.37.0 in the `alpine:3` image: its help text
  (`nc --help`) states neither behavior. The text describes each option in
  1 line, such as "-w SEC Timeout for connects and final net reads".
- `nc` of OpenBSD (https://man.openbsd.org/nc.1): `-N` promises the
  shutdown after the end of the input, but the manual does not say what nc
  does when the remote end shuts down its side.
- socat (https://manpages.debian.org/unstable/socat/socat.1.en.html,
  socat 1.8.1.3): after 1 channel reaches EOF, "socat waits <timeout>
  [timeval] seconds before terminating", and `-t` sets the 1 timeout for
  both directions. A short timeout cuts an answer that the box sends later
  than the timeout after the end of the request. A long timeout keeps socat
  running for that long after the box shuts down its side.
- The stream proxy of nginx with `proxy_half_close`: it is not used,
  because its code is much larger than the copy of a connection needs.
