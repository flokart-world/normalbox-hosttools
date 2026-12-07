#!/bin/sh
# Runs the tests that need the systemd user manager in a container that
# runs systemd. The script needs only the Docker CLI and a daemon, so it
# also runs with the per-workspace DinD.
set -eu

root=$(cd "$(dirname "$0")/../.." && pwd)
image=normalbox-systemd-test
report=/home/tester/logout-probe.txt
# UserStopDelaySec of logind.conf(5) is 10 seconds by default, and the
# probe must report after that delay.
report_timeout_in_seconds=60
boot_timeout_in_seconds=60

docker build -q -t "$image" "$root/tests/systemd" > /dev/null
container=$(docker run -d --privileged --cgroupns=private \
    --tmpfs /run --tmpfs /run/lock "$image")
trap 'docker rm -f "$container" > /dev/null' EXIT
# dash does not run the trap of EXIT when a signal ends the script, so the
# trap of the signals ends the script with exit.
trap 'exit 1' HUP INT TERM

# systemctl fails until systemd in the container has opened its socket.
# The units for the hardware of a host fail in a container, so systemd
# reports degraded when the boot ends.
elapsed=0
until state=$(docker exec "$container" systemctl is-system-running --wait 2> /dev/null); do
    case $state in
        degraded) break ;;
    esac
    if [ "$elapsed" -ge "$boot_timeout_in_seconds" ]; then
        echo "systemd in the container did not boot in $boot_timeout_in_seconds seconds" >&2
        exit 1
    fi
    sleep 1
    elapsed=$((elapsed + 1))
done

# A bind mount resolves on the host of the daemon, which does not have
# this tree when the daemon is a DinD.
tar -C "$root" --exclude=__pycache__ -cf - normalbox tests |
    docker exec -i -u tester "$container" \
        sh -c 'mkdir /home/tester/hosttools && tar -C /home/tester/hosttools -xf -'

# su -l opens a logind session, which starts the user manager and the
# session bus, and ends the session when the command exits.
run_in_session() {
    docker exec "$container" su -l tester -c "cd hosttools && $1"
}

run_in_session 'env NORMALBOX_SYSTEMD_TESTS=1 python3 -m unittest tests.test_user_scopes tests.test_link_hook'

# The session of the probe is the last session of tester, so its end
# stops the user manager.
run_in_session "python3 -m tests.systemd.logout_probe $report"
elapsed=0
while :; do
    actual=$(docker exec "$container" cat "$report")
    if [ "$actual" != waiting ]; then
        break
    fi
    if [ "$elapsed" -ge "$report_timeout_in_seconds" ]; then
        echo "the probe got no SIGTERM in $report_timeout_in_seconds seconds" >&2
        exit 1
    fi
    sleep 1
    elapsed=$((elapsed + 1))
done
if [ "$actual" != ok ]; then
    echo "the probe reported: $actual" >&2
    exit 1
fi
echo "the probe got SIGTERM at the end of the last session"
