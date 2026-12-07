#!/bin/sh
[ "$1" = -d ] && [ "$2" = "$WSL_DISTRO_NAME" ] && [ "$3" = -e ] \
    || { echo "wsl.exe got: $*" >&2; exit 2; }
[ "$(pwd)" = "$(dirname "$0")" ] || { echo "wsl.exe started in $(pwd)" >&2; exit 2; }
# Each part ends with exec, which keeps the pid, so $$ is the pid of the keeper.
echo $$ > "$KEEPER_PID_FILE"
shift 3
case "$FAKE_WSL_PART" in
    watcher) WSL_INTEROP="$FAKE_WSL_INTEROP" exec "$@" ;;
    output) echo "$FAKE_WSL_OUTPUT"; exec sleep "$FAKE_WSL_SLEEP_IN_SEC" ;;
    interrupt) kill -ALRM $PPID; exec sleep "$FAKE_WSL_SLEEP_IN_SEC" ;;
esac
echo "fake wsl.exe: unknown FAKE_WSL_PART: $FAKE_WSL_PART" >&2
exit 2
