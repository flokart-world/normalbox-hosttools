# Setting up the host for DinD

This file shows 1 way to set up a host for the feature `dind`, which
[features/dind.md](features/dind.md) describes. The setup runs each DinD
in a container of a rootless Docker daemon, which runs as the dedicated
user `dockerbot`. The DinD container is privileged, but only in the user
namespace of `dockerbot`. So a program that escapes the DinD container
gets only the rights of `dockerbot`. The setup uses `/run/dockerbot` as
`root`:

```yaml
configurations:
  dind:
    root: /run/dockerbot
```

A container on a DinD sends its packets through the rootless daemon,
and not through the network namespace of the box. So the egress limits
of normalbox, which [egress.md](egress.md) describes, do not apply to
it. The step that installs the egress limits of `dockerbot` limits the
destinations of the packets of `dockerbot` on the host instead, which
include the packets of these containers.

The setup needs systemd, and Docker Engine from the apt repository of
Docker. The commands use `sudo`. Paste each block of commands separately,
because `sudo` reads the pasted lines that follow it as its input.

On WSL, the setup has the following risks. The steps that are marked
"On WSL" restrict them.

- A container on a DinD can connect to Windows over vsock, because vsock
  is not bound to a network namespace. The seccomp filter of
  `dockerd-seccomp` covers every process that the rootless daemon
  starts, which includes the DinD containers and the containers on them.
- A program that escapes to `dockerbot` can run Windows programs and
  read the Windows drives. The ACL of `/run/WSL` and the mount options
  of the Windows drives deny these to `dockerbot`.

The filter of `dockerd-seccomp` does not cover a program that escapes to
`dockerbot`. Such a program can start a process outside the rootless
daemon, for example through the user manager of `dockerbot`. It can also
remove the drop-in that selects the filter.

## Steps

1. Install the packages:

   ```bash
   sudo apt-get install -y uidmap dbus-user-session docker-ce-rootless-extras acl slirp4netns nftables python3-nftables
   ```

   On WSL, also install the package for `dockerd-seccomp`:

   ```bash
   sudo apt-get install -y python3-seccomp
   ```

2. Create the user `dockerbot`:

   ```bash
   sudo useradd -m -s /bin/bash dockerbot
   ```

   `/etc/subuid` and `/etc/subgid` must each have a line
   `dockerbot:<start>:65536`. `useradd` adds these lines when
   `/etc/login.defs` defines `SUB_UID_COUNT` and `SUB_GID_COUNT`. When a
   line is missing, add a range that does not overlap the other ranges:

   ```bash
   sudo usermod --add-subuids 300000-365535 --add-subgids 300000-365535 dockerbot
   ```

3. Install the egress limits of `dockerbot`. The program
   `dockerbot-egress` holds rules of nftables in the network namespace
   of the host. The rules reject each packet from a socket of `dockerbot`
   to an address that is not public. Run the following commands in the
   clone of this repository that the host runs the tools from. The first
   2 commands install the program and the systemd unit that runs it:

   ```bash
   sudo install -D -m 0755 dind_host/dockerbot_egress.py /usr/local/libexec/dockerbot-egress
   ```

   ```bash
   sudo install -D -m 0644 dind_host/dockerbot-egress.service /etc/systemd/system/dockerbot-egress.service
   ```

   An update of the clone does not change the installed files. Run the
   `install` commands of this step again, then
   `sudo systemctl daemon-reload`, and then
   `sudo systemctl restart dockerbot-egress`, to install a new version.
   The restart also restarts the user manager of `dockerbot`, and with it
   each DinD.

   Bind the user manager of `dockerbot` to the unit:

   ```bash
   sudo install -D -m 0644 dind_host/user-manager-egress.conf /etc/systemd/system/user@$(id -u dockerbot).service.d/egress.conf
   ```

   Start the unit:

   ```bash
   sudo systemctl daemon-reload
   ```

   ```bash
   sudo systemctl start dockerbot-egress
   ```

   The following commands check the rules:

   ```bash
   sudo nft list table inet dockerbot-egress
   ```

   ```bash
   sudo -u dockerbot bash -c 'echo > /dev/tcp/127.0.0.1/9'
   ```

   ```bash
   bash -c 'echo > /dev/tcp/127.0.0.1/9'
   ```

   The first command must print the table, with the UID of `dockerbot`
   and the range of its subordinate UIDs in the chain `output`. The
   second command must fail with `No route to host`, which is the error
   of a rejected packet. The third command must fail with `Connection
   refused` when no program listens on port 9, because the rules do not
   apply to the other users.

   The reasons for the parts are as follows:

   - The rules select a packet by the user of its socket (`meta skuid`
     in `nft(8)`). slirp4netns connects the network namespace of the
     rootless daemon to the networks of the host, and it runs on the host
     as a process of `dockerbot` ("user-mode networking" in
     `slirp4netns(1)`). So the packets of the DinD containers, and of the
     containers on them, leave the host from sockets of `dockerbot`.
     The step that starts the DinD of each workspace checks this on the
     host. The rules do not depend on the capabilities that these
     containers have in their own network namespaces.
   - A process in a user namespace of `dockerbot` can have a subordinate
     UID of `dockerbot` (`newuidmap(1)`). So the rules also select these
     UIDs, which the program gets from `getsubids` of the package
     `uidmap`.
   - A public address is an address outside the networks of "Public
     addresses" in [egress.md](egress.md). The program has its own copy
     of these networks. The user who runs the tools can write the files
     of normalbox, and a program of root must read only the files that
     only root can write. A test compares the copy with the networks of
     normalbox.
   - The rules accept a packet to port 53 of each name server in
     `/etc/resolv.conf` of the host, because such a server can have an
     address that is not public. An example is the loopback address of
     systemd-resolved, which the DNS server of slirp4netns reaches
     ("FILTERING CONNECTIONS" in `slirp4netns(1)`). A container on a
     DinD can therefore send any packet to port 53 of these servers.
   - The rules have no exception for the answer to a connection that
     another host opened. The setup publishes no port of the rootless
     daemon, so no host connects to a program of `dockerbot`.
   - The table has the flag `owner`. Only the process that created such
     a table can change it, and the kernel removes the table when that
     process ends (`nft(8)`). So a command that removes every table,
     such as `nft flush ruleset`, keeps the rules. The rules exist
     exactly while the program runs.
   - The unit has the type `notify`, and the program sends the message
     after it has loaded the rules. So systemd starts the user manager of
     `dockerbot` after the rules exist. When the program cannot load the
     rules, the user manager does not start, and no DinD runs.
   - `BindsTo` makes systemd stop the user manager of `dockerbot`, and
     with it each DinD, when the program ends. So no DinD runs without
     the rules.
   - The program reads the name servers and the subordinate UIDs again
     every few seconds, and replaces the rules when they have changed. When
     such a read fails, the program keeps the loaded rules, and it writes
     the error to the journal. The program does not detect a file that
     another program is writing. The rules from such a read apply until
     the next read.
   - root owns the program and the unit, so `dockerbot` cannot change
     them or the rules. The rules also apply to a program that escapes
     to `dockerbot`.

   The following was checked in a container with systemd 257,
   slirp4netns 1.2.1, and nftables 1.1.3 with its Python binding, on
   Linux 6.18.58.1-microsoft-standard-WSL2. The tests of the repository
   repeat a part of these checks.

   - A program in a network namespace behind slirp4netns, which ran as
     `dockerbot`, connected to a public site, and resolved a name
     through the DNS server of slirp4netns. Its connection to a
     container at a private address ended with a timeout.
   - A program of `dockerbot` on the host got `No route to host` from a
     closed loopback port. A program of another user got `Connection
     refused` from that port.
   - A program with a subordinate UID of `dockerbot` could not connect
     to the container at the private address. A program of root
     connected to that container.
   - A client at a private address got `Connection refused` from a
     closed port of the host. The kernel sends that answer without a
     socket.
   - `nft flush ruleset` of root kept the table. `nft delete table` of
     root failed with `Operation not permitted`.
   - After the program was killed, the table was gone, and the user
     manager of `dockerbot` was stopped.
   - The user manager of `dockerbot` did not start when
     `/etc/resolv.conf` had a name server that is not an IP address.
   - After a boot, the unit was active before the user manager started.
   - The program replaced the rules after a change of the name servers
     and after a change of the subordinate UIDs. It kept the rules while
     a file had a line that it could not read.
   - `nft` refused a rule with the address `fe80::1%eth0`.

   The following was checked with the rootless daemon of this setup, on
   a host with systemd 255, slirp4netns 1.2.1, and nftables 1.0.9 with
   its Python binding, on WSL:

   - The commands of this step that check the rules gave the results
     that this step states.
   - A container on a DinD connected to a public site, and could not
     connect to a port of a private address of the host. This is the
     check of the step that starts the DinD of each workspace.
   - After a restart of WSL, the unit `dockerbot-egress` was active.

   The following was not checked:

   - A program that `dockerbot` runs with the set-user-ID bit of another
     user. Such a program can open a socket whose user the rules do not
     select.
   - A network driver of RootlessKit other than slirp4netns.
   - A packet over IPv6. The rules for IPv6 were loaded, but no packet
     was sent over IPv6.

4. Make the user manager of `dockerbot` run without a login, so that the
   DinD containers also start after a restart of the host:

   ```bash
   sudo loginctl enable-linger dockerbot
   ```

   ```bash
   sudo systemctl start user@$(id -u dockerbot)
   ```

5. Define a function that runs a command as `dockerbot` in its user
   session. Run this step as the user who runs the tools, and run it
   again in each new shell:

   ```bash
   dockerbot_uid=$(id -u dockerbot)
   as_dockerbot() {
     sudo -iu dockerbot env XDG_RUNTIME_DIR=/run/user/$dockerbot_uid \
       DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$dockerbot_uid/bus \
       DOCKER_HOST=unix:///run/user/$dockerbot_uid/docker.sock "$@"
   }
   ```

6. Create `/run/dockerbot` at each boot. The default ACL gives the user
   who runs the tools access to the directory of each workspace and to
   the socket in it:

   ```bash
   sudo tee /etc/tmpfiles.d/dockerbot.conf >/dev/null <<EOF
   d  /run/dockerbot  0750 dockerbot dockerbot -
   a+ /run/dockerbot  -    -         -         - user:$(id -u):rx,default:user:$(id -u):rwx,default:mask::rwx
   EOF
   ```

   On WSL, also deny `dockerbot` the access to `/run/WSL` at each boot:

   ```bash
   echo 'a+ /run/WSL - - - - user:dockerbot:---' | sudo tee -a /etc/tmpfiles.d/dockerbot.conf
   ```

   WSL runs a Windows program through the sockets in `/run/WSL`.
   `ls -l /run/WSL` shows the mode of the sockets. With the mode
   `srwxrwxrwx`, every user can use them. The ACL entry of `dockerbot`
   takes precedence over the entry `other`, so only `dockerbot` cannot
   enter the directory.

   The setup does not deny `dockerbot` the access to `/init`, which runs
   the Windows programs for the binfmt entry `WSLInterop`.
   `cat /proc/sys/fs/binfmt_misc/WSLInterop` shows the flags of the
   entry. With the flag `F`, the kernel opens the program of the entry
   when the entry is installed, and runs the opened program later
   (`Documentation/admin-guide/binfmt-misc.rst` of Linux). So a
   permission on the path `/init` does not apply to it.

   On every host, the following command applies
   `/etc/tmpfiles.d/dockerbot.conf`:

   ```bash
   sudo systemd-tmpfiles --create /etc/tmpfiles.d/dockerbot.conf
   ```

   This step must come before the step that installs the rootless
   daemon. `dockerd-rootless.sh` of Docker 29.10.1 starts the daemon
   with the option `--copy-up=/run` of RootlessKit, so the daemon sees a
   copy of `/run` that is taken when it starts. A daemon that does not
   see `/run/dockerbot` creates the directory in its copy when a DinD
   starts. The socket of the DinD is then in that copy, where the user who
   runs the tools cannot reach it.

7. On WSL, install the program `dockerd-seccomp`, which starts `dockerd`
   under the seccomp filter:

   ```bash
   sudo install -D -m 0755 /dev/stdin /usr/local/libexec/dockerd-seccomp <<'EOF'
   #!/usr/bin/python3 -I
   """Starts dockerd under a seccomp filter that denies AF_VSOCK, io_uring and 32-bit ABIs."""
   import errno
   import os
   import socket
   import sys

   import seccomp

   # The filter covers only the native architecture, so a system call of the
   # i386 or x32 ABI gets the default action for a foreign architecture,
   # which ends the process. This also closes socketcall(2) of the i386 ABI,
   # whose socket family seccomp cannot read.
   syscall_filter = seccomp.SyscallFilter(defaction=seccomp.ALLOW)
   # Setuid programs in containers must keep working. The process holds
   # CAP_SYS_ADMIN in the RootlessKit user namespace, so the kernel accepts
   # the filter without no_new_privs.
   syscall_filter.set_attr(seccomp.Attr.CTL_NNP, 0)
   syscall_filter.add_rule(
       seccomp.ERRNO(errno.EAFNOSUPPORT), "socket", seccomp.Arg(0, seccomp.EQ, socket.AF_VSOCK)
   )
   # IORING_OP_SOCKET creates a socket without the socket system call, so the
   # rule above cannot see its family. ENOSYS is the error of a kernel that
   # is built without io_uring.
   for name in ("io_uring_setup", "io_uring_enter", "io_uring_register"):
       syscall_filter.add_rule(seccomp.ERRNO(errno.ENOSYS), name)
   syscall_filter.load()
   os.execvp("dockerd", ["dockerd", *sys.argv[1:]])
   EOF
   ```

   The following command must print the version of `dockerd`:

   ```bash
   sudo /usr/local/libexec/dockerd-seccomp --version
   ```

   - Docker does not apply its seccomp profile to a privileged
     container. So the filter is installed on the rootless daemon, and
     the DinD container receives the filter from the daemon.
   - root owns the program, so `dockerbot` cannot change it.
   - The programs in the containers cannot use io_uring, and 32-bit
     programs (the i386 and x32 ABIs) do not run there.

8. Install the rootless daemon of `dockerbot`. On WSL, first run the
   following commands, which make the daemon start through
   `dockerd-seccomp`:

   ```bash
   as_dockerbot bash -s <<'OUTER'
   mkdir -p ~/.config/systemd/user/docker.service.d
   cat > ~/.config/systemd/user/docker.service.d/seccomp.conf <<'EOF'
   [Service]
   Environment=DOCKERD=/usr/local/libexec/dockerd-seccomp
   EOF
   OUTER
   ```

   `dockerd-rootless.sh` of Docker 29.10.1 runs the program in the
   variable `DOCKERD`, and runs `dockerd` only when the variable is empty.
   So if `dockerd-seccomp` is missing, the daemon does not start, and
   `dockerd` does not run in its place.

   The following commands install the daemon on every host:

   ```bash
   as_dockerbot bash -s <<'OUTER'
   mkdir -p ~/.config/systemd/user/docker.service.d
   cat > ~/.config/systemd/user/docker.service.d/net.conf <<'EOF'
   [Service]
   Environment=DOCKERD_ROOTLESS_ROOTLESSKIT_NET=slirp4netns
   EOF
   dockerd-rootless-setuptool.sh install
   OUTER
   ```

   The drop-ins exist before the setup tool starts the daemon for the
   first time, so the first start already uses them. `net.conf` selects
   slirp4netns, which is the network of RootlessKit that this setup was
   checked with. Without `net.conf`, `dockerd-rootless.sh` of Docker
   29.10.1 chooses slirp4netns before pasta, which the package `passt`
   installs. Other versions can choose in another order. In 1 case on
   Ubuntu 24.04 with pasta, the containers on a bridge network could open
   a TCP connection but could not exchange data. This case was not
   reproduced, and its cause is unknown.

   On WSL, the following commands check the filter:

   ```bash
   as_dockerbot bash -s <<'OUTER'
   grep -E '^(Seccomp|NoNewPrivs):' /proc/$(pgrep -u "$(id -u)" -x dockerd | head -1)/status
   docker run --rm --init --privileged python:3-alpine python -c "import socket; socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)"
   docker run --rm --init --privileged python:3-alpine python -c "import ctypes, os; ctypes.CDLL(None, use_errno=True).syscall(425, 1, ctypes.create_string_buffer(120)); print(os.strerror(ctypes.get_errno()))"
   docker run --rm --init --privileged --platform linux/386 i386/busybox true; echo $?
   docker run --rm --init --privileged python:3-alpine python -c "import ctypes; ctypes.CDLL(None).syscall(0x40000000 | 39)"; echo $?
   OUTER
   ```

   The expected results are as follows:

   - The first command prints `Seccomp: 2` and `NoNewPrivs: 0`.
   - The second command fails with `OSError: [Errno 97] Address family
     not supported by protocol`.
   - The third command calls `io_uring_setup`, which is the system call
     425, with a buffer of the size of `struct io_uring_params` (120
     bytes). It prints `Function not implemented`.
   - The fourth command runs an i386 program, and prints `159`, which is
     the status of a process that `SIGSYS` ended.
   - The fifth command calls `getpid` through the x32 ABI, which is the
     system call 39 with the bit `0x40000000`. It prints `159`.

9. Install a systemd unit that runs the DinD of a workspace:

   ```bash
   as_dockerbot bash -s <<'OUTER'
   cat > ~/.config/systemd/user/dind@.service <<'EOF'
   [Unit]
   Description=DinD of workspace %i
   Requires=docker.service
   After=docker.service

   [Service]
   Environment=DOCKER_HOST=unix://%t/docker.sock
   ExecStartPre=/bin/mkdir -p /run/dockerbot/%i
   ExecStartPre=-/usr/bin/docker rm -f dind-%i
   ExecStartPre=-/usr/bin/docker network create dind-%i-net
   ExecStart=/usr/bin/docker run --rm --name dind-%i \
     --privileged \
     --network dind-%i-net \
       -v dind-%i-data:/var/lib/docker \
     -v /run/dockerbot/%i:/run/dind \
     docker:dind \
     dockerd --host=unix:///run/dind/docker.sock
   ExecStop=/usr/bin/docker stop -t 20 dind-%i
   Restart=on-failure
   RestartSec=5

   [Install]
   WantedBy=default.target
   EOF
   systemctl --user daemon-reload
   docker pull docker:dind
   OUTER
   ```

   The reasons for the lines are as follows:

   - `Environment=DOCKER_HOST=...` makes the `docker` commands of the
     unit use the rootless daemon. `%t` is `XDG_RUNTIME_DIR` in a unit of
     a user manager.
   - `docker rm -f` removes a container that an earlier failure left.
   - Each DinD container has its own network, so the DinD containers of
     2 workspaces cannot reach each other.
   - The data of the DinD is kept in the volume `dind-<name>-data`, which
     `--rm` does not remove.
   - The command starts with `dockerd`, so the entrypoint of the image
     does not add its default arguments, and does not create TLS
     certificates. The default arguments make the DinD listen on TCP
     port 2375 or 2376 of every address (`dockerd-entrypoint.sh` of
     `docker:dind` 29.10.1).
   - `dockerd` runs with `live-restore` disabled, which is its default.

10. Start the DinD of each workspace. `<name>` is the name of the
    workspace in `trust.yaml`:

    ```bash
    as_dockerbot systemctl --user enable --now dind@<name>
    ```

    The following command prints the ID of the DinD container when the
    user who runs the tools can use the socket:

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker info --format '{{.Name}}'
    ```

    The following commands check the egress limits of `dockerbot` from
    a container on the DinD. Run the first command in another terminal. It
    serves an empty directory on port 8999 of each address of the host
    until you end it:

    ```bash
    python3 -m http.server --directory "$(mktemp -d)" 8999
    ```

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker run --rm busybox sh -c "wget -q -T 5 -O /dev/null http://example.com && echo public; wget -q -T 5 -O /dev/null http://$(hostname -I | cut -d' ' -f1):8999 && echo private"
    ```

    The second command connects to a public site, and then to the first
    address of the host that `hostname -I` prints. When that address is
    not public, the command must print `public` and must not print
    `private`.

11. On WSL, make the Windows drives readable only by the user who runs
    the tools. Without the option `metadata`, a file of a Windows drive
    has the same permission bits for the owner, the group and the other
    users, which WSL derives from the permissions of the Windows user.
    So every Linux user can read the files that the Windows user can
    read ("File permissions for WSL" of Microsoft). The option `umask`
    applies only with the option `metadata` ("Advanced settings
    configuration in WSL" of Microsoft).

    When `/etc/wsl.conf` has no section `[automount]`, the following
    command adds the section with the options:

    ```bash
    printf '\n[automount]\noptions = "metadata,uid=%s,gid=%s,umask=077"\n' "$(id -u)" "$(id -g)" | sudo tee -a /etc/wsl.conf
    ```

    When `/etc/wsl.conf` has the section already, add the options of the
    command above to the line `options` of the section.

    The options apply after a restart of WSL. Run `wsl --shutdown` from
    Windows to restart WSL. The restart stops every program in WSL.

    After the restart, check the restrictions:

    ```bash
    sudo -u dockerbot ls /mnt/c/Users
    ```

    ```bash
    sudo -iu dockerbot /mnt/c/Windows/System32/cmd.exe /c whoami
    ```

    ```bash
    getfacl -p /run/WSL | grep dockerbot
    ```

    The first command must fail with `Permission denied`. The second
    command must print only error messages. The third command must print
    `user:dockerbot:---`.

## Removing the DinD of a workspace

The following commands remove the DinD of a workspace, with its data:

```bash
as_dockerbot bash -s <<'OUTER'
systemctl --user disable --now dind@<name>
docker volume rm dind-<name>-data
docker network rm dind-<name>-net
rm -rf /run/dockerbot/<name>
OUTER
```
