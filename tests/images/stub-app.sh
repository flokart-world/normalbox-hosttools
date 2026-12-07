#!/bin/sh
echo "$*" >/tmp/app-arguments
echo "${NORMALBOX_STATUS_DIR:-}" >/tmp/app-status-dir
if [ -n "${XDG_RUNTIME_DIR:-}" ]; then
    stat -c %a "$XDG_RUNTIME_DIR" >/tmp/app-runtime-dir-mode
fi
echo "the app ran"
if [ -z "${STUB_APP_EXIT_AT_ONCE:-}" ]; then
    # The run ends when the app exits, so the report must come first.
    for _ in $(seq @STUB_WAIT_IN_SEC@); do
        grep -qF "start.sh failed" "$NORMALBOX_STATUS_DIR/problems" \
            && grep -qF "start.sh failed" "$NORMALBOX_STATUS_DIR/start.log" \
            && break
        sleep 1
    done
fi
exit "${STUB_APP_STATUS:-0}"
