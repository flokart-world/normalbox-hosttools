FROM debian:trixie-slim
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        dbus-user-session libpam-systemd nftables procps python3-nftables python3-seccomp \
        slirp4netns sudo systemd systemd-sysv uidmap util-linux \
    && rm -rf /var/lib/apt/lists/*
# newuidmap maps only an ID that the user namespace of this container has.
# The daemon of the test can be rootless, and its containers then have only
# the IDs that /etc/subuid gives to the daemon, such as 0 to 65536. So the
# subordinate IDs of dockerbot are below 65536.
RUN useradd -m dockerbot \
    && useradd -m bystander \
    && echo dockerbot:20000:1000 | tee /etc/subuid > /etc/subgid \
    && systemctl mask console-getty.service getty@tty1.service systemd-firstboot.service
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
