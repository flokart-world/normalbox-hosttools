FROM debian:trixie-slim
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        dbus-user-session libpam-systemd python3 systemd systemd-sysv \
    && rm -rf /var/lib/apt/lists/*
# The tests log in with su, so the container needs neither a login on a
# console nor the setup of the first boot.
RUN useradd -m -u 1000 tester \
    && systemctl mask console-getty.service getty@tty1.service systemd-firstboot.service
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
