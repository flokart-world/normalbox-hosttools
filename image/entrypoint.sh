#!/bin/bash
set -euo pipefail

token_file=/run/normalbox/token
workspace=${NORMALBOX_WORKSPACE:?}
commit=${NORMALBOX_COMMIT:?}
port=${NORMALBOX_EDITOR_PORT:?}
# The variable is set, and is empty when the workspace has no extension.
extensions=${NORMALBOX_EXTENSIONS?}
server_download_timeout_in_sec=300
request_timeout_in_sec=10
status_extension=/usr/local/lib/normalbox/normalbox-status.vsix

# The status extension reads the variable in the extension host of the
# server. On VS Code 1.148.0, /proc showed that the server process inherits
# it from serve-web.
# TODO: Check that the extension host inherits it too.
export NORMALBOX_STATUS_DIR=/tmp/normalbox
problems=$NORMALBOX_STATUS_DIR/problems
log=$NORMALBOX_STATUS_DIR/start.log
mkdir -p "$NORMALBOX_STATUS_DIR"
: >"$problems"
: >"$log"

report_problem() {
    echo "normalbox: $1" >&2
    echo "$1" >>"$problems"
}

code serve-web \
    --host=0.0.0.0 --port="$port" \
    --accept-server-license-terms \
    --disable-telemetry \
    --connection-token-file="$token_file" \
    --commit-id="$commit" \
    --default-folder="$workspace" &
editor=$!

# The log holds the output of the steps below, and not the output of the
# editor, which has already started.
exec > >(tee -a "$log") 2> >(tee -a "$log" >&2)

# On VS Code 1.148.0, serve-web downloads the server on the first request,
# and the CLI of that server installs the extensions for serve-web.
server_cli=$HOME/.vscode/cli/serve-web/$commit/bin/code-server
token=$(cat "$token_file")
deadline=$((SECONDS + server_download_timeout_in_sec))
while [ ! -x "$server_cli" ] && [ "$SECONDS" -lt "$deadline" ]; do
    # The script exits at once, so that the container stops with the
    # editor instead of after the wait. An exit before the download is a
    # failure even with the status 0.
    if ! kill -0 "$editor" 2>/dev/null; then
        echo "normalbox: the editor exited before its server was downloaded" >&2
        wait "$editor" || exit
        exit 1
    fi
    # The URL goes through stdin, because the token must not appear in the
    # arguments of a process, which other users of the host can read.
    printf 'url = "http://127.0.0.1:%s/?tkn=%s"\n' "$port" "$token" \
        | curl -s -o /dev/null --max-time "$request_timeout_in_sec" --config - || true
    sleep 1
done

# The editor must keep running when an extension is missing, because the
# person can install the extension from the editor.
if [ ! -x "$server_cli" ]; then
    report_problem "the server of the editor was not downloaded, so no extension was installed"
else
    # The status extension comes first, so that it can show the problems of
    # the other steps. On VS Code 1.148.0, a VSIX file replaces an installed
    # copy of the same version, so the copy of this image is used.
    "$server_cli" --install-extension "$status_extension" \
        || report_problem "cannot install the status extension of normalbox"
    for extension in $extensions; do
        "$server_cli" --install-extension "$extension" \
            || report_problem "cannot install $extension"
    done
fi

# The editor must keep running when the start script fails, because the
# person needs the editor to fix the script.
start_script=$workspace/.normalbox/start.sh
if [ -f "$start_script" ]; then
    (cd "$workspace" && bash "$start_script") \
        || report_problem "$start_script failed"
fi

wait "$editor"
