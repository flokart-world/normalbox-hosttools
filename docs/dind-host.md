# Setting up the host for DinD

This file shows 1 way to set up a host for the feature `dind`, which
[features/dind.md](features/dind.md) describes. The setup runs the DinD
of each workspace in a container of a rootless Docker daemon of that
workspace. Each rootless daemon runs as the dedicated user `dockerbot`.

The DinD is itself a rootless daemon, and its container is not
privileged. So the containers on the DinD run in a user namespace of the
DinD, which is a child of the user namespace of the rootless daemon of
the workspace. A container has its capabilities only in the namespaces
that its user namespace owns (`user_namespaces(7)`), so a container on
the DinD has none in the namespaces of that rootless daemon. The kernel
binds some of its state to a user namespace, and `CAP_SYS_ADMIN` in the
user namespace of a daemon would let a container change the state that
the daemon uses. An example is binfmt_misc. A program with that
capability can mount binfmt_misc and register an interpreter. The kernel
then runs the interpreter in the place of each program that a process of
that user namespace executes (`load_binfmt_misc` in `fs/binfmt_misc.c`
of Linux 6.18).

The setup does not support a privileged container on the DinD. Docker
gives such a container a writable `/sys` ("Escalate container
privileges" in the reference of `docker container run`), and `/sys` of
the DinD container is read-only, because that container is not
privileged. Linux 7.0 refuses to mount a writable sysfs in a user
namespace whose mount namespace has only a read-only one
(`mnt_already_visible` in `fs/namespace.c`), so the container does not
start there.

Each workspace has its own rootless daemon, because each rootless daemon
has its own user namespace. So a container on the DinD of 1 workspace
also has no capability in a namespace of the DinD of another workspace.

The seccomp filter of the rootless daemons denies the system calls of
the kernel keyrings (`keyrings(7)`). The kernel decides the rights to a
key by the UID, and the containers of each workspace have the same UIDs
on the host. Without the filter, a container of 1 workspace could read
the keys of a container of another workspace.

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
its container in this setup without a vulnerability. A program that
escapes to `dockerbot` reaches the DinD of each workspace, because each
rootless daemon runs as `dockerbot`.

The setup uses `/run/dockerbot` as `root`. normalbox runs the DinD of a
workspace through the program `dockerbot-dind`, which the user who runs
the tools runs as `dockerbot` with `sudo`:

```yaml
configurations:
  dind:
    root: /run/dockerbot
    command: [sudo, -n, -u, dockerbot, /usr/local/libexec/dockerbot-dind]
```

A container on a DinD sends its packets through the rootless daemon of
its workspace, and not through the network namespace of the box. So the
egress limits of normalbox, which [egress.md](egress.md) describes, do
not apply to it. The step that installs the egress limits of `dockerbot`
limits the destinations of the packets of `dockerbot` on the host
instead, which include the packets of these containers.

The setup needs systemd, and Docker Engine from the apt repository of
Docker. The commands use `sudo`. Paste each block of commands separately,
because `sudo` reads the pasted lines that follow it as its input. Run
the commands in the root directory of this repository, because they
install files of the directory `dind_host/`.

On WSL, the setup has the following risks. The steps that are marked
"On WSL" restrict them. The list holds only the risks that the authors
of normalbox know.
["What normalbox does not protect"](design.md#what-normalbox-does-not-protect)
states this limit.

- A program that escapes to `dockerbot` can run Windows programs and
  read the Windows drives. The mode of `/run/WSL` and the mount options
  of the Windows drives deny these to `dockerbot` and to its subordinate
  UIDs.
- A program that escapes to `dockerbot` can open `/dev/dxg`, through
  which a program uses the GPU of Windows. The kernel 6.18.58.1 of WSL gives
  the device the mode `0666` (`drivers/hv/dxgkrnl/dxgmodule.c` at the
  tag `linux-msft-wsl-6.18.58.1` of microsoft/WSL2-Linux-Kernel). The
  step that limits the devices of `dockerbot` denies the device. That
  step is for every host.

## Steps

1. Install the packages:

   ```bash
   sudo apt-get install -y uidmap dbus-user-session docker-ce-rootless-extras acl slirp4netns nftables python3-nftables python3-seccomp procps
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

4. Limit the devices that the processes of `dockerbot` can open. A
   program that escapes to `dockerbot` has the device files of the host.
   It can open a device when the mode of the device file gives the
   permission to the other users, and when the device requires no
   capability on the host. An example is `/dev/kmsg` on a host whose
   `kernel.dmesg_restrict` is 0. A program reads the log of the kernel
   of the host from that device. With the value 1, the device requires
   `CAP_SYSLOG` ("dmesg_restrict" in
   `Documentation/admin-guide/sysctl/kernel.rst` of Linux).

   This setup does not rely on the mode of a device file to deny a
   device, because a program that runs as root in the box can create a
   device file of any device with any mode. Docker gives the capability
   `MKNOD` to a container by default (`daemon/pkg/oci/caps/defaults.go`
   of Docker Engine 29.10.1), and runc lets a container create the file
   of each device (`AllowedDevices` in
   `libcontainer/specconv/spec_linux.go` of runc 1.5.3). The limit of
   this step applies to the type and the numbers of the device that a
   process opens, and not to the file ("Device controller" in
   `Documentation/admin-guide/cgroup-v2.rst` of Linux 6.18).

   Install the drop-in of the user manager of `dockerbot`:

   ```bash
   sudo install -D -m 0644 dind_host/user-manager-devices.conf /etc/systemd/system/user@$(id -u dockerbot).service.d/devices.conf
   ```

   Make systemd read the installed file:

   ```bash
   sudo systemctl daemon-reload
   ```

   The next step starts the user manager with the drop-in.

   - The drop-in allows `/dev/net/tun`, which slirp4netns needs, and the
     devices that `DevicePolicy=closed` of systemd allows
     (`systemd.resource-control(5)`). It denies every other device.
   - Each rootless daemon, each DinD and each container on a DinD run in
     the control group of the user manager. So the limit covers them.
     The limit also covers a process in them that has a subordinate UID
     of `dockerbot`.
   - The limit does not cover a process of `dockerbot` outside that
     control group, such as a command of `sudo -u dockerbot`.
   - The programs in the containers cannot use a file system of FUSE,
     which needs `/dev/fuse`. On WSL, they cannot use the GPU, which
     needs `/dev/dxg`.
   - This setup does not support a rootless daemon whose storage driver
     is `fuse-overlayfs`, because that driver needs `/dev/fuse`. The
     step that checks the setup with the DinD of 1 workspace checks the
     driver. With the storage driver `overlayfs`, a rootless daemon runs
     under the limit.
   - root owns the drop-in, so `dockerbot` cannot change it.

5. Make the user manager of `dockerbot` run without a login, so that
   normalbox can start a DinD while `dockerbot` has no session:

   ```bash
   sudo loginctl enable-linger dockerbot
   ```

   ```bash
   sudo systemctl start user@$(id -u dockerbot)
   ```

6. Define a function that runs a command as `dockerbot` in its user
   session. Run this step as the user who runs the tools, and run it
   again in each new shell:

   ```bash
   dockerbot_uid=$(id -u dockerbot)
   as_dockerbot() {
     sudo -iu dockerbot env XDG_RUNTIME_DIR=/run/user/$dockerbot_uid \
       DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$dockerbot_uid/bus "$@"
   }
   ```

7. Create `/run/dockerbot` at each boot. The default ACL gives the user
   who runs the tools access to the directory of each workspace and to
   the socket in it:

   ```bash
   sudo tee /etc/tmpfiles.d/dockerbot.conf >/dev/null <<EOF
   d  /run/dockerbot  0750 dockerbot dockerbot -
   a+ /run/dockerbot  -    -         -         - user:$(id -u):rx,default:user:$(id -u):rwx,default:mask::rwx
   EOF
   ```

   Apply the file:

   ```bash
   sudo systemd-tmpfiles --create /etc/tmpfiles.d/dockerbot.conf
   ```

   `dockerbot-dind` gives the other users each permission on the
   directory of each workspace, because the DinD creates its socket with
   a subordinate UID of `dockerbot`. The mode `0750` of `/run/dockerbot`
   denies these directories to the other users of the host.

8. Install the program `dockerd-seccomp`, which starts `dockerd`
   under the seccomp filter:

   ```bash
   sudo install -D -m 0755 dind_host/dockerd_seccomp.py /usr/local/libexec/dockerd-seccomp
   ```

   The following command must print the version of `dockerd`:

   ```bash
   sudo /usr/local/libexec/dockerd-seccomp --version
   ```

   - The filter denies the sockets of vsock, which connects a virtual
     machine and the machine that runs it (`vsock(7)`). The default
     seccomp profile of Docker also denies them, for the purpose that
     ["The seccomp profile"](builder.md#the-seccomp-profile) quotes.
   - The DinD container runs without the seccomp profile of Docker, and
     a program in the box can start a container on the DinD without the
     profile. So the filter is installed on each rootless daemon. It
     covers every process that the daemon starts, which includes the
     DinD container and the containers on it.
   - root owns the program, so `dockerbot` cannot change it.
   - The programs in the containers cannot use io_uring or the kernel
     keyrings, and 32-bit programs (the i386 and x32 ABIs) do not run
     there.
   - The filter does not cover a program that escapes to `dockerbot`.
     Such a program can start a process outside the rootless daemons,
     for example through the user manager of `dockerbot`.

9. Check that `dockerbot` can run a rootless daemon. The following
   command must print `Requirements are satisfied`:

   ```bash
   as_dockerbot dockerd-rootless-setuptool.sh check
   ```

   The setup does not use the action `install` of this tool. That
   action installs 1 rootless daemon that starts at the boot of the
   host.

10. Let the user who runs the tools run the DinD of a workspace.
    Install the program `dockerbot-dind`:

    ```bash
    sudo install -D -m 0755 dind_host/dockerbot_dind.py /usr/local/libexec/dockerbot-dind
    ```

    Install the file that gives the DinD its subordinate IDs.
    `dockerbot-dind` mounts the file in the DinD container:

    ```bash
    sudo install -D -m 0644 dind_host/dind-subordinate-ids /usr/local/share/dockerbot-dind/dind-subordinate-ids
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

    `dockerbot-dind run <name>` runs the DinD of the workspace `<name>`
    as the unit `dind-<name>` of the user manager of the user who runs
    the program:

    - The program prints `READY` when the DinD has created its socket.
      The first run of a workspace takes longer, because the rootless
      daemon of the workspace pulls the image `docker:dind-rootless`.
    - The DinD stops when the standard input of the program reaches its
      end, also after `dockerbot-dind` and `sudo` have been killed.
    - systemd creates the units when the program runs, so the setup
      installs no file for the units, and nothing starts the DinD at the
      boot of the host.
    - The output of the rootless daemon and of the DinD container goes
      to the journal. The following command shows it:

      ```bash
      sudo journalctl --identifier=dind-<name>
      ```

    `dockerbot-dind stop <name>` stops the DinD of the workspace. The
    program returns the status 0 only when the DinD has stopped.

    The reasons for the parts of the installation are as follows:

    - root owns the program, so the user who runs the tools cannot
      change what the rule of `sudo` allows.
    - root owns the file of the subordinate IDs, so `dockerbot` cannot
      give the DinD the ID of `dockerbot` itself.
    - The rule allows any arguments. The program accepts only an action
      and a name that has the form of the name of a workspace of
      normalbox.

11. Add the setting `command` to `trust.yaml`, as the example at the top of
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

    The following command prints the storage driver of the rootless
    daemon of the workspace. It must not print `fuse-overlayfs`, which
    the limit of the devices does not support:

    ```bash
    as_dockerbot docker --host unix:///run/user/$dockerbot_uid/dockerbot-dind/<name>/docker.sock info --format '{{.Driver}}'
    ```

    The following command prints the IDs of a container on the DinD. It
    must print 3 lines with the numbers `0 1000 1`, `1 1 999` and
    `1000 1001 64536`, which show that the container runs in a user
    namespace of the DinD and that no ID of the container is
    `dockerbot`:

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker run --rm busybox cat /proc/self/uid_map
    ```

    Check the seccomp filter. The following command must print
    `Seccomp: 2` and `NoNewPrivs: 0`:

    ```bash
    sudo grep -E '^(Seccomp|NoNewPrivs):' /proc/$(sudo cat /run/user/$dockerbot_uid/dockerbot-dind/<name>/docker.pid)/status
    ```

    The commands of the following checks run their containers without
    the seccomp profile of Docker, because that profile denies some of
    the same system calls.

    The following command creates a socket of vsock in a container on
    the DinD. It must fail with
    `OSError: [Errno 97] Address family not supported by protocol`:

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker run --rm --init --security-opt seccomp=unconfined python:3-alpine python -c "import socket; socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)"
    ```

    The following command calls `socket`, which is the system call 41
    on x86-64. The family is the family of vsock (40) with 1 set bit in
    the upper 32 bits of the argument. The kernel reads only the lower
    32 bits of the family (`seccomp(2)`), so the filter must also refuse
    this value. The command must print
    `Address family not supported by protocol`:

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker run --rm --init --security-opt seccomp=unconfined python:3-alpine python -c "import ctypes, os; ctypes.CDLL(None, use_errno=True).syscall(41, ctypes.c_ulong((1 << 32) | 40), 1, 0); print(os.strerror(ctypes.get_errno()))"
    ```

    The following command calls `io_uring_setup`, which is the system
    call 425, with a buffer of the size of `struct io_uring_params` (120
    bytes). It must print `Function not implemented`:

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker run --rm --init --security-opt seccomp=unconfined python:3-alpine python -c "import ctypes, os; ctypes.CDLL(None, use_errno=True).syscall(425, 1, ctypes.create_string_buffer(120)); print(os.strerror(ctypes.get_errno()))"
    ```

    The following command calls `keyctl`, which is the system call 250
    on x86-64. The arguments are the operation `KEYCTL_GET_KEYRING_ID`
    (0), the session keyring (`KEY_SPEC_SESSION_KEYRING`, -3) and the
    value 0, with which the kernel creates no keyring (`keyctl(2)`). The
    command must print `Function not implemented`:

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker run --rm --init --security-opt seccomp=unconfined python:3-alpine python -c "import ctypes, os; ctypes.CDLL(None, use_errno=True).syscall(250, 0, -3, 0); print(os.strerror(ctypes.get_errno()))"
    ```

    The following command runs an i386 program. It must print `159`,
    which is the status of a process that `SIGSYS` ended:

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker run --rm --init --security-opt seccomp=unconfined --platform linux/386 i386/busybox true; echo $?
    ```

    The following command calls `getpid` through the x32 ABI, which is
    the system call 39 with the bit `0x40000000`. It must print `159`:

    ```bash
    DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker run --rm --init --security-opt seccomp=unconfined python:3-alpine python -c "import ctypes; ctypes.CDLL(None).syscall(0x40000000 | 39)"; echo $?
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

    Check the limit of the devices from a privileged container on the
    rootless daemon of the workspace. The following command opens
    `/dev/fuse`, which is not in the list of the drop-in `devices.conf`.
    It must fail with `Operation not permitted`:

    ```bash
    as_dockerbot docker --host unix:///run/user/$dockerbot_uid/dockerbot-dind/<name>/docker.sock run --rm --privileged busybox sh -c ': < /dev/fuse'
    ```

    Press Ctrl+D in the terminal of `dockerbot-dind`. The end of the
    input stops the DinD, and the program returns.

    The following command must print `inactive`, because the slice of
    the workspace has stopped. `<slice>` is `dind_<name>.slice`, with
    `_` in the place of each `-` of `<name>`:

    ```bash
    as_dockerbot systemctl --user is-active <slice>
    ```

12. On WSL, let only the members of the group `winusers` run Windows
    programs. WSL runs a Windows program through the sockets in
    `/run/WSL`. `ls -ld /run/WSL` shows the mode of the directory, and
    `ls -l /run/WSL` shows the mode of the sockets. With the modes
    `drwxrwxrwx` and `srwxrwxrwx`, every user can use the sockets.

    Create the group as a system group:

    ```bash
    sudo groupadd --system winusers
    ```

    The following command prints the GID of the group:

    ```bash
    getent group winusers
    ```

    The GID must be outside the range of `dockerbot` in `/etc/subgid`,
    because a process that has a subordinate UID of `dockerbot` can run
    with any GID of that range.

    Add the user who runs the tools to the group. Run this command as
    that user:

    ```bash
    sudo usermod -aG winusers "$(id -un)"
    ```

    Do not add `dockerbot` to the group.

    Set the group and the mode of `/run/WSL` at each boot:

    ```bash
    echo 'z /run/WSL 0750 root winusers -' | sudo tee /etc/tmpfiles.d/wsl-interop.conf >/dev/null
    ```

    The reasons for the parts of the setting are as follows:

    - The mode gives the other users no permission on the directory. So
      a user who is not a member cannot connect to a socket in the
      directory, regardless of the mode of the socket.
    - The setting allows a group, and does not deny `dockerbot` with an
      ACL entry. Such an entry applies only to a process that has the
      UID of `dockerbot`. A program that escapes to `dockerbot` can
      start a process that has a subordinate UID of `dockerbot`, and the
      entry `other` applies to that process.
    - The mode gives the members no write permission on the directory,
      so a member cannot replace the socket of another session. The
      members can use the sockets without the write permission on the
      directory, because the members do not create the sockets. WSL
      3.0.5 creates each socket in a process that runs as root. Only a
      child of that process switches to the UID of the user
      (`src/linux/init/init.cpp` and `src/linux/init/config.cpp` of
      WSL).

    The authors of normalbox know no documentation in which Microsoft
    states how WSL creates `/run/WSL` and the sockets. So the
    restriction depends on the implementation of WSL. An update of WSL
    can make the restriction ineffective, and this step does not
    guarantee the restriction after such an update.

    The setup does not deny `dockerbot` the access to `/init`, which runs
    the Windows programs for the binfmt entry `WSLInterop`.
    `cat /proc/sys/fs/binfmt_misc/WSLInterop` shows the flags of the
    entry. With the flag `F`, the kernel opens the program of the entry
    when the entry is installed, and runs the opened program later
    (`Documentation/admin-guide/binfmt-misc.rst` of Linux). So a
    permission on the path `/init` does not apply to it.

    The membership and the setting apply after the restart of WSL in the
    next step.

13. On WSL, make the Windows drives readable only by the user who runs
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

    The following command must print `drwxr-x--- root winusers`:

    ```bash
    stat -c '%A %U %G' /run/WSL
    ```

    The following command must print the name of the Windows user,
    because the user who runs the tools is a member of `winusers`:

    ```bash
    /mnt/c/Windows/System32/cmd.exe /c whoami
    ```

    The following command must fail with `Permission denied`:

    ```bash
    sudo -u dockerbot ls /run/WSL
    ```

    The following command runs `ls` with the first subordinate UID and
    the first subordinate GID of `dockerbot`. It must fail with
    `Permission denied`:

    ```bash
    sudo setpriv --reuid="$(awk -F: '$1 == "dockerbot" { print $2; exit }' /etc/subuid)" --regid="$(awk -F: '$1 == "dockerbot" { print $2; exit }' /etc/subgid)" --clear-groups ls /run/WSL
    ```

## The egress limits of `dockerbot`

This section states the reasons for the parts of the egress limits of
`dockerbot`.

### The packets that the rules select

The rules select a packet by the user of its socket (`meta skuid` in
`nft(8)`). slirp4netns connects the network namespace of a rootless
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
host opened. The setup publishes no port of a rootless daemon, so no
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
it each DinD, when the program ends. `After` makes systemd stop the user
manager before the program when the unit stops or restarts. So the rules
exist until each DinD has stopped.

When the program ends without a stop of the unit, for example when a
signal kills it, the kernel removes the table first, and systemd stops
the user manager after that. From the end of the program until the user
manager has stopped, no rule applies to the packets of `dockerbot`.
`TimeoutStopSec` of the user manager limits that time.

A table that also has the flag `persist` stays after the end of the
process that created it, so the rules would apply until the user manager
has stopped. The bundled program does not set the flag, so that it works
with nftables earlier than version 1.1.0. If your environment supports
this flag, you can modify the program to do so.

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

The reload replaces the rules in 1 transaction of nftables.
`systemctl reload` returns after the program has loaded the new rules.
When the name servers or the subordinate UIDs cannot be read, or when
nftables refuses the new rules, `systemctl reload` fails, and the loaded
rules stay. The following command shows the error:

```bash
sudo journalctl --unit=dockerbot-egress
```

The unit requests the reload through the socket
`/run/dockerbot-egress/reload.sock`. Only root can enter the directory
of the socket, so only root can request a reload. The program ignores
`SIGHUP`.

root owns the program and the unit, so `dockerbot` cannot change them or
the rules.

## Removing the DinD of a workspace

The following commands remove the data of the DinD of a workspace. Stop
the workspace first. Subordinate UIDs of `dockerbot` own files of the
data, so the first command removes the data in a user namespace of
`dockerbot`:

```bash
as_dockerbot bash -s <<'OUTER'
rootlesskit rm -rf ~/.local/share/dockerbot-dind/<name>
rm -rf /run/dockerbot/<name>
OUTER
```
