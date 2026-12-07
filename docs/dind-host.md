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

The setup needs systemd, and Docker Engine from the apt repository of
Docker. The commands use `sudo`. Paste each block of commands separately,
because `sudo` reads the pasted lines that follow it as its input.

On WSL, the setup has the following risks. The steps that are marked
"On WSL" restrict them.

- A container on a DinD can connect to Windows over vsock, because vsock
  is not bound to a network namespace. The seccomp filter of step 6
  covers every process that the rootless daemon starts, which includes
  the DinD containers and the containers on them.
- A program that escapes to `dockerbot` can run Windows programs and
  read the Windows drives. Steps 5 and 10 deny these to `dockerbot`.

The filter of step 6 does not cover a program that escapes to
`dockerbot`. Such a program can start a process outside the rootless
daemon, for example through the user manager of `dockerbot`. It can also
remove the drop-in of step 7 that selects the filter.

## Steps

1. Install the packages:

   ```bash
   sudo apt-get install -y uidmap dbus-user-session docker-ce-rootless-extras acl slirp4netns
   ```

   On WSL, also install the package for step 6:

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

3. Make the user manager of `dockerbot` run without a login, so that the
   DinD containers also start after a restart of the host:

   ```bash
   sudo loginctl enable-linger dockerbot
   ```

   ```bash
   sudo systemctl start user@$(id -u dockerbot)
   ```

4. Define a function that runs a command as `dockerbot` in its user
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

5. Create `/run/dockerbot` at each boot. The default ACL gives the user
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

   This step must come before step 7. `dockerd-rootless.sh` of Docker
   29.10.1 starts the daemon with the option `--copy-up=/run` of
   RootlessKit, so the daemon
   sees a copy of `/run` that is taken when it starts. A daemon that does
   not see `/run/dockerbot` creates the directory in its copy when a DinD
   starts. The socket of the DinD is then in that copy, where the user
   who runs the tools cannot reach it.

6. On WSL, install the program `dockerd-seccomp`, which starts `dockerd`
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

7. Install the rootless daemon of `dockerbot`. On WSL, first run the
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

8. Install a systemd unit that runs the DinD of a workspace:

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

9. Start the DinD of each workspace. `<name>` is the name of the
   workspace in `trust.yaml`:

   ```bash
   as_dockerbot systemctl --user enable --now dind@<name>
   ```

   The following command prints the ID of the DinD container when the
   user who runs the tools can use the socket:

   ```bash
   DOCKER_HOST=unix:///run/dockerbot/<name>/docker.sock docker info --format '{{.Name}}'
   ```

10. On WSL, make the Windows drives readable only by the user who runs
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
