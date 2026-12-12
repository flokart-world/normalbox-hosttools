# Setting up the host for DinD

This file shows 1 way to set up a host for the feature `dind`, which
[features/dind.md](features/dind.md) describes. The setup runs each DinD
in a container of a rootless Docker daemon, which runs as the dedicated
user `dockerbot`. The DinD container is privileged, but only in the user
namespace of `dockerbot`. So a program that escapes the DinD container
gets only the rights of `dockerbot`.

A program can leave its container when a program that runs the
containers has a vulnerability. An example is CVE-2024-21626 of runc.
Its advisory states: "an attacker could cause a newly-spawned container
process (from `runc exec`) to have a working directory in the host
filesystem namespace, allowing for a container escape"
(https://github.com/opencontainers/runc/security/advisories/GHSA-xr7r-f8xq-vfvv).
This file calls a program that left its container in such a way "a
program that escapes to `dockerbot`". The setup accepts the risk of such
a vulnerability, and the steps that restrict such a program limit its
damage. The authors of normalbox know no way in which a program leaves
its container in this setup without a vulnerability.

The setup uses `/run/dockerbot` as `root`. normalbox runs the DinD of a
workspace through the program `dockerbot-dind`, which the user who runs
the tools runs as `dockerbot` with `sudo`:

```yaml
configurations:
  dind:
    root: /run/dockerbot
    run: [sudo, -n, -u, dockerbot, /usr/local/libexec/dockerbot-dind, run]
```

A container on a DinD sends its packets through the rootless daemon,
and not through the network namespace of the box. So the egress limits
of normalbox, which [egress.md](egress.md) describes, do not apply to
it. The step that installs the egress limits of `dockerbot` limits the
destinations of the packets of `dockerbot` on the host instead, which
include the packets of these containers.

The setup needs systemd, and Docker Engine from the apt repository of
Docker. The commands use `sudo`. Paste each block of commands separately,
because `sudo` reads the pasted lines that follow it as its input. Run
the commands in the root directory of this repository, because they
install files of the directory `dind_host/`.

On WSL, the setup has the following risks. The steps that are marked
"On WSL" restrict them.

- A container on a DinD can connect to Windows over vsock, for the
  following reasons:
  - vsock connects a virtual machine to its host (`vsock(7)`). WSL 2
    runs its Linux kernel in a virtual machine on Windows ("What is the
    Windows Subsystem for Linux?" of Microsoft).
  - Linux 6.18 keeps the sockets of vsock in tables that all network
    namespaces share (`net/vmw_vsock/af_vsock.c`). So the network
    namespace of a container does not limit its sockets of vsock.

  The seccomp filter of `dockerd-seccomp` covers every process that the
  rootless daemon starts, which includes the DinD containers and the
  containers on them.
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
   sudo apt-get install -y uidmap dbus-user-session docker-ce-rootless-extras acl slirp4netns nftables python3-nftables procps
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
   to an address that is not public.
   ["The egress limits of `dockerbot`"](#the-egress-limits-of-dockerbot)
   states the reasons for the parts that this step installs.

   Install the program:

   ```bash
   sudo install -D -m 0755 dind_host/dockerbot_egress.py /usr/local/libexec/dockerbot-egress
   ```

   Install the systemd unit that runs the program:

   ```bash
   sudo install -D -m 0644 dind_host/dockerbot-egress.service /etc/systemd/system/dockerbot-egress.service
   ```

   Bind the user manager of `dockerbot` to the unit:

   ```bash
   sudo install -D -m 0644 dind_host/user-manager-egress.conf /etc/systemd/system/user@$(id -u dockerbot).service.d/egress.conf
   ```

   Make systemd read the installed files:

   ```bash
   sudo systemctl daemon-reload
   ```

   Start the unit:

   ```bash
   sudo systemctl start dockerbot-egress
   ```

   The following command must print the table, with the UID of
   `dockerbot` and the range of its subordinate UIDs in the chain
   `output`:

   ```bash
   sudo nft list table inet dockerbot-egress
   ```

   The following command must fail with `No route to host`, which is the
   error of a rejected packet:

   ```bash
   sudo -u dockerbot bash -c 'echo > /dev/tcp/127.0.0.1/9'
   ```

   The following command must fail with `Connection refused` when no
   program listens on port 9, because the rules do not apply to the
   other users:

   ```bash
   bash -c 'echo > /dev/tcp/127.0.0.1/9'
   ```

4. Make the user manager of `dockerbot` run without a login, so that
   normalbox can start a DinD while `dockerbot` has no session:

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
   sudo install -D -m 0755 dind_host/dockerd_seccomp.py /usr/local/libexec/dockerd-seccomp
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

8. Install the rootless daemon of `dockerbot`. Create the directory of
   the drop-ins of the daemon:

   ```bash
   sudo -u dockerbot mkdir -p ~dockerbot/.config/systemd/user/docker.service.d
   ```

   On WSL, install the drop-in that makes the daemon start through
   `dockerd-seccomp`:

   ```bash
   sudo install -o dockerbot -g dockerbot -m 0644 dind_host/docker-seccomp.conf ~dockerbot/.config/systemd/user/docker.service.d/seccomp.conf
   ```

   `dockerd-rootless.sh` of Docker 29.10.1 runs the program in the
   variable `DOCKERD`, and runs `dockerd` only when the variable is empty.
   So if `dockerd-seccomp` is missing, the daemon does not start, and
   `dockerd` does not run in its place.

   On every host, install the drop-in that selects slirp4netns:

   ```bash
   sudo install -o dockerbot -g dockerbot -m 0644 dind_host/docker-net.conf ~dockerbot/.config/systemd/user/docker.service.d/net.conf
   ```

   Install the daemon:

   ```bash
   as_dockerbot dockerd-rootless-setuptool.sh install
   ```

   The drop-ins exist before the setup tool starts the daemon for the
   first time, so the first start already uses them. `net.conf` selects
   slirp4netns, because the tests of the egress limits run only with
   slirp4netns. Without `net.conf`, `dockerd-rootless.sh` of Docker
   29.10.1 chooses slirp4netns before pasta, which the package `passt`
   installs. Other versions can choose in another order.

   On WSL, check the filter. The following command must print
   `Seccomp: 2` and `NoNewPrivs: 0`:

   ```bash
   as_dockerbot bash -s <<'OUTER'
   grep -E '^(Seccomp|NoNewPrivs):' /proc/$(pgrep -u "$(id -u)" -x dockerd | head -1)/status
   OUTER
   ```

   The following command creates a socket of vsock, and must fail with
   `OSError: [Errno 97] Address family not supported by protocol`:

   ```bash
   as_dockerbot bash -s <<'OUTER'
   docker run --rm --init --privileged python:3-alpine python -c "import socket; socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)"
   OUTER
   ```

   The following command calls `io_uring_setup`, which is the system
   call 425, with a buffer of the size of `struct io_uring_params` (120
   bytes). It must print `Function not implemented`:

   ```bash
   as_dockerbot bash -s <<'OUTER'
   docker run --rm --init --privileged python:3-alpine python -c "import ctypes, os; ctypes.CDLL(None, use_errno=True).syscall(425, 1, ctypes.create_string_buffer(120)); print(os.strerror(ctypes.get_errno()))"
   OUTER
   ```

   The following command runs an i386 program. It must print `159`,
   which is the status of a process that `SIGSYS` ended:

   ```bash
   as_dockerbot bash -s <<'OUTER'
   docker run --rm --init --privileged --platform linux/386 i386/busybox true; echo $?
   OUTER
   ```

   The following command calls `getpid` through the x32 ABI, which is
   the system call 39 with the bit `0x40000000`. It must print `159`:

   ```bash
   as_dockerbot bash -s <<'OUTER'
   docker run --rm --init --privileged python:3-alpine python -c "import ctypes; ctypes.CDLL(None).syscall(0x40000000 | 39)"; echo $?
   OUTER
   ```

9. Install the systemd unit that runs the DinD of a workspace:

   ```bash
   sudo install -o dockerbot -g dockerbot -m 0644 dind_host/dind@.service ~dockerbot/.config/systemd/user/dind@.service
   ```

   Make the user manager read the unit:

   ```bash
   as_dockerbot systemctl --user daemon-reload
   ```

   Pull the image of the DinD:

   ```bash
   as_dockerbot docker pull docker:dind
   ```

   Only the program of the next step starts the unit. A start with
   `systemctl` fails.

   The reasons for the lines of `dind@.service` are as follows:

   - `Environment=DOCKER_HOST=...` makes the `docker` commands of the
     unit use the rootless daemon. `%t` is `XDG_RUNTIME_DIR` in a unit of
     a user manager.
   - `BindsTo` and `After` name the unit `dind-input-<name>`, which
     holds the standard input of `dockerbot-dind`. The next step
     describes the unit. systemd stops
     the DinD when that unit stops, and the DinD does not start without
     that unit (`systemd.unit(5)`).
   - `docker rm -f` removes a container that an earlier failure left.
   - `docker network create` and `--network` give each DinD container
     its own network, so the DinD containers of 2 workspaces cannot
     reach each other.
   - `-v dind-%i-data:/var/lib/docker` keeps the data of the DinD in the
     volume `dind-<name>-data`, which `--rm` does not remove.
   - The command of the container starts with `dockerd`, so the
     entrypoint of the image does not add its default arguments, and
     does not create TLS certificates. The default arguments make the
     DinD listen on TCP port 2375 or 2376 of every address
     (`dockerd-entrypoint.sh` of `docker:dind` 29.10.1).
   - `docker stop` makes the rootless daemon stop the DinD container.
     The kernel then ends each process in the PID namespace of the
     container (`pid_namespaces(7)`), which includes the containers on
     the DinD. So the stop does not depend on the `dockerd` of the DinD.
   - The unit has no `Restart`. The unit `dind-input-<name>` stops when
     the DinD fails, so the DinD cannot start again.
   - The unit has no section `[Install]`, so `systemctl enable` cannot
     make the DinD start at the boot of the host.

10. Let the user who runs the tools run the DinD of a workspace.
    Install the program `dockerbot-dind`:

    ```bash
    sudo install -D -m 0755 dind_host/dockerbot_dind.py /usr/local/libexec/dockerbot-dind
    ```

    Install the rule of `sudo` that lets the user run the program as
    `dockerbot` without a password. Run this command as the user who
    runs the tools:

    ```bash
    rule=$(mktemp)
    echo "$(id -un) ALL=(dockerbot) NOPASSWD: /usr/local/libexec/dockerbot-dind" > "$rule"
    ```

    The following command must print `parsed OK`. Install the rule only
    after it does, because `sudo` stops working when a file in
    `/etc/sudoers.d` has a syntax error:

    ```bash
    sudo visudo -cf "$rule"
    ```

    ```bash
    sudo install -m 0440 "$rule" /etc/sudoers.d/dockerbot-dind
    rm "$rule"
    ```

    `dockerbot-dind run <name>` does the following in the user manager
    of the user who runs it:

    1. It stops the units of an earlier run of the workspace, and removes
       the socket that the run left. So the socket of an earlier run does
       not show that the DinD is ready. A program in the box can also
       put another file at the path of the socket.
    2. It starts the unit `dind-input-<name>` with `systemd-run --pipe`,
       which gives the standard input and the standard output of the
       program to the process of the unit (`systemd-run(1)`). The unit
       is bound to `dind@<name>`, so systemd starts the DinD with it.
    3. The process of the unit prints `READY` when the socket exists, and
       ends when the standard input reaches its end.
    4. systemd then stops `dind@<name>`. The program waits for the stop,
       and fails when the rootless daemon still has the DinD container.

    The reasons for the parts are as follows:

    - A process of the user manager of `dockerbot` holds the standard
      input. So the DinD stops when the input ends, also after
      `dockerbot-dind` and `sudo` have been killed. The DinD also stops
      when the process that holds the input is killed, because its unit
      stops.
    - root owns the program, so the user who runs the tools cannot
      change what the rule of `sudo` allows.
    - The rule allows any arguments. The program accepts only an action
      and a name that has the form of the name of a workspace of
      normalbox.

11. Add the setting `run` to `trust.yaml`, as the example at the top of
    this file shows. With `-n`, `sudo` fails when it needs a password,
    and does not ask for it.

    Check the setup with the DinD of 1 workspace. `<name>` is the name
    of the workspace in `trust.yaml`. Run the DinD in a terminal. The
    command prints `READY`, and then waits for the end of its input:

    ```bash
    sudo -n -u dockerbot /usr/local/libexec/dockerbot-dind run <name>
    ```

    Run the commands of the checks below in another terminal.

    The following command prints the ID of the DinD container when the
    user who runs the tools can use the socket:

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker info --format '{{.Name}}'
    ```

    Check the egress limits of `dockerbot` from a container on the
    DinD. Run the following command in a terminal of its own. It serves an
    empty directory on port 8999 of each address of the host until you
    end it:

    ```bash
    python3 -m http.server --directory "$(mktemp -d)" 8999
    ```

    The following command connects to a public site, and then to the first
    address of the host that `hostname -I` prints. When that address is
    not public, the command must print `public` and must not print
    `private`:

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker run --rm busybox sh -c "wget -q -T 5 -O /dev/null http://example.com && echo public; wget -q -T 5 -O /dev/null http://$(hostname -I | cut -d' ' -f1):8999 && echo private"
    ```

    Press Ctrl+D in the terminal of `dockerbot-dind`. The end of the
    input stops the DinD, and the program returns.

    The following command must print nothing, because the DinD
    container does not run:

    ```bash
    as_dockerbot docker ps -q --filter name=dind-<name>
    ```

12. On WSL, make the Windows drives readable only by the user who runs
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

    After the restart, check the restrictions. The following command
    must fail with `Permission denied`:

    ```bash
    sudo -u dockerbot ls /mnt/c/Users
    ```

    The following command must print only error messages:

    ```bash
    sudo -iu dockerbot /mnt/c/Windows/System32/cmd.exe /c whoami
    ```

    The following command must print `user:dockerbot:---`:

    ```bash
    getfacl -p /run/WSL | grep dockerbot
    ```

## The egress limits of `dockerbot`

This section states the reasons for the parts of the egress limits of
`dockerbot`.

### The packets that the rules select

The rules select a packet by the user of its socket (`meta skuid` in
`nft(8)`). slirp4netns connects the network namespace of the rootless
daemon to the networks of the host, and it runs on the host as a process
of `dockerbot` ("user-mode networking" in `slirp4netns(1)`). So the
packets of the DinD containers, and of the containers on them, leave the
host from sockets of `dockerbot`. The step that adds the settings to
`trust.yaml` checks this on the host. The rules do not depend on the
capabilities that these containers have in their own network namespaces.

A process in a user namespace of `dockerbot` can have a subordinate UID
of `dockerbot` (`newuidmap(1)`). So the rules also select these UIDs,
which the program gets from `getsubids` of the package `uidmap`.

The rules also apply to a program that escapes to `dockerbot`.

### The destinations that the rules reject

The rules reject a packet to an address that is not public. A public
address is an address outside the networks of
["Public addresses"](egress.md#public-addresses). The program has its
own copy of these networks. The user who runs the tools can write the
files of normalbox, and a program of root must read only the files that
only root can write. A test compares the copy with the networks of
normalbox.

The rules accept a packet to port 53 of each name server in
`/etc/resolv.conf` of the host, because such a server can have an
address that is not public. An example is the loopback address of
systemd-resolved, which the DNS server of slirp4netns reaches
("FILTERING CONNECTIONS" in `slirp4netns(1)`). A container on a DinD can
therefore send any packet to port 53 of these servers.

The rules have no exception for the answer to a connection that another
host opened. The setup publishes no port of the rootless daemon, so no
host connects to a program of `dockerbot`.

### The table of the rules

The table has the flag `owner`. Only the process that created such a
table can change it, and the kernel removes the table when that process
ends (`nft(8)`). So a command that removes every table, such as
`nft flush ruleset`, keeps the rules. The rules exist exactly while the
program runs.

### The unit `dockerbot-egress.service`

The unit has the type `notify`, and the program sends the message after
it has loaded the rules. So systemd starts the user manager of
`dockerbot` after the rules exist. When the program cannot load the
rules, the user manager does not start, and no DinD runs.

### The drop-in `egress.conf` of the user manager

`BindsTo` makes systemd stop the user manager of `dockerbot`, and with
it each DinD, when the program ends. So no DinD runs without the rules.

### The program `dockerbot-egress`

The program reads the name servers and the subordinate UIDs when it
starts and when the unit reloads. After a change of the subordinate UIDs
of `dockerbot`, or of the name servers in `/etc/resolv.conf`, reload the
unit:

```bash
sudo systemctl reload dockerbot-egress
```

Until the reload, the rules do not select a new subordinate UID, so
they do not limit a process that has such a UID. Until the reload, the
rules also reject a packet to a new name server whose address is not
public. This holds also when a program changes `/etc/resolv.conf`, for
example a DHCP client.

A restart of the unit would also apply the change, but the end of the
program stops each DinD.

The reload replaces the rules in 1 transaction of nftables. When the
name servers or the subordinate UIDs cannot be read, `systemctl reload`
fails, and the loaded rules stay. The following command shows the error:

```bash
sudo journalctl --unit=dockerbot-egress
```

root owns the program and the unit, so `dockerbot` cannot change them or
the rules.

## Removing the DinD of a workspace

The following commands remove the data of the DinD of a workspace. Stop
the workspace first:

```bash
as_dockerbot bash -s <<'OUTER'
docker volume rm dind-<name>-data
docker network rm dind-<name>-net
rm -rf /run/dockerbot/<name>
OUTER
```
