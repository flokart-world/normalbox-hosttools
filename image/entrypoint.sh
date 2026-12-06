#!/bin/bash
set -euo pipefail

workspace=${NORMALBOX_WORKSPACE:?}
if [ "$#" -eq 0 ]; then
    echo "normalbox: no command of the app was given" >&2
    exit 1
fi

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

# The box gets a new /tmp at each start, so a runtime directory that the
# image puts there does not exist yet. A program in a terminal of the editor
# can need the directory before the start script of the workspace runs.
if [ -n "${XDG_RUNTIME_DIR:-}" ]; then
    install -d -m 0700 "$XDG_RUNTIME_DIR" \
        || report_problem "cannot create the directory $XDG_RUNTIME_DIR of XDG_RUNTIME_DIR"
fi

"$@" &
app=$!

# The log gets the output of the start script. The redirection does not reach
# the app, which has already started.
exec > >(tee -a "$log") 2> >(tee -a "$log" >&2)

# The app must keep running when the start script fails, because the person
# needs the app to fix the script. The script runs in the background, so that
# the container stops with the app also while the script runs.
start_script=$workspace/.normalbox/start.sh
if [ -f "$start_script" ]; then
    { (cd "$workspace" && bash "$start_script") \
        || report_problem "$start_script failed"; } &
fi

wait "$app"
