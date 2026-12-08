#!/bin/bash
# Starts VS Code as serve-web, and installs the harness and the extensions in
# its server.
set -euo pipefail

token_file=/run/normalbox/token
workspace=${NORMALBOX_WORKSPACE:?}
commit=${NORMALBOX_VSCODE_COMMIT:?}
port=${NORMALBOX_APP_PORT:?}
extensions=${NORMALBOX_VSCODE_EXTENSIONS?}
server_download_timeout_in_sec=300
request_timeout_in_sec=10
harness=/usr/local/lib/normalbox/vscode/harness.vsix
harness_id=${NORMALBOX_VSCODE_HARNESS_ID:?}

# The harness reads NORMALBOX_STATUS_DIR in the extension host of the server.
# On VS Code 1.149.0, /proc/<pid>/environ of the extension host held it,
# because the extension host inherits it from serve-web.
status_dir=${NORMALBOX_STATUS_DIR:?}
problems=$status_dir/problems
log=$status_dir/start.log

report_problem() {
    echo "normalbox: $1" >&2
    echo "$1" >>"$problems"
}

record_dir=$HOME/.vscode-server/normalbox
record_path=$record_dir/configured-extensions

# Prints each line of $1 in lower case, and skips the empty lines.
print_lowercase_lines() {
    local line
    while IFS= read -r line; do
        if [ -n "$line" ]; then
            printf '%s\n' "${line,,}"
        fi
    done <<<"$1"
}

contains_line() {
    [[ $'\n'$1$'\n' == *$'\n'"$2"$'\n'* ]]
}

# Prints the ids of the configured extensions in lower case, 1 per line. The
# ids are compared in lower case, because the configuration can write an id
# in another case than the list of the CLI.
print_configured_extension_ids() {
    local configured_extension configured_extension_ids=
    for configured_extension in $extensions; do
        configured_extension_ids+=${configured_extension%@*}$'\n'
    done
    print_lowercase_lines "$configured_extension_ids"
}

# Prints the ids of the installed extensions in lower case, 1 per line.
# Fails when the CLI cannot list them.
print_installed_extension_ids() {
    local list_output
    list_output=$("$server_cli" --list-extensions) || return 1
    print_lowercase_lines "$list_output"
}

# Prints the record, which write_record wrote in lower case. Fails when the
# record exists and cannot be read.
read_record() {
    if [ -e "$record_path" ]; then
        cat "$record_path"
    fi
}

# Uninstalls each extension that the image or the configuration installed
# and no longer lists. The recorded ids $1 of the last start list the
# extensions that the configuration was responsible for.
remove_dropped_extensions() {
    local recorded_extension_ids=$1 kept_extension_ids installed_extension_id_lines
    local installed_extension_id lowercase_harness_id publisher
    local -a installed_extension_ids
    lowercase_harness_id=$(print_lowercase_lines "$harness_id")
    publisher=${lowercase_harness_id%%.*}
    kept_extension_ids=$lowercase_harness_id
    # A configured extension is kept, because a failed install would leave
    # it uninstalled.
    kept_extension_ids+=$'\n'$(print_configured_extension_ids)
    if ! installed_extension_id_lines=$(print_installed_extension_ids); then
        report_problem "cannot list the installed extensions, so no dropped extension was removed"
        return 0
    fi
    mapfile -t installed_extension_ids <<<"$installed_extension_id_lines"
    for installed_extension_id in "${installed_extension_ids[@]}"; do
        if [ -z "$installed_extension_id" ] \
            || contains_line "$kept_extension_ids" "$installed_extension_id"; then
            continue
        fi
        # The image or the configuration is assumed to install every
        # extension of the publisher of the harness. The user may have
        # installed any other extension in VS Code, so the record decides.
        if [[ $installed_extension_id == "$publisher".* ]] \
            || contains_line "$recorded_extension_ids" "$installed_extension_id"; then
            # On VS Code 1.148.0, the server CLI ignored the case of an id,
            # and uninstalled normalbox.status for NormalBox.Status.
            "$server_cli" --uninstall-extension "$installed_extension_id" \
                || report_problem "cannot uninstall $installed_extension_id"
        fi
    done
}

# Prints each of the recorded ids $1 whose extension is still installed, 1
# per line. Prints all the recorded ids when the installed extensions cannot
# be listed.
print_installed_recorded_extension_ids() {
    local recorded_extension_ids=$1 installed_extension_ids installed_extension_id
    if ! installed_extension_ids=$(print_installed_extension_ids); then
        # The record keeps all the ids, because no later start uninstalls
        # the extension of an id that the record drops. A later start that
        # can list the extensions drops each id whose extension is not
        # installed.
        report_problem "cannot list the installed extensions, so the record keeps every recorded extension"
        printf '%s\n' "$recorded_extension_ids"
        return 0
    fi
    while IFS= read -r installed_extension_id; do
        if contains_line "$recorded_extension_ids" "$installed_extension_id"; then
            printf '%s\n' "$installed_extension_id"
        fi
    done <<<"$installed_extension_ids"
}

# Replaces the record with the ids in $1, 1 per line.
write_record() {
    local id new_record_text=
    while IFS= read -r id; do
        if [ -n "$id" ] && ! contains_line "$new_record_text" "$id"; then
            new_record_text+=$id$'\n'
        fi
    done <<<"$1"
    { mkdir -p "$record_dir" \
        && printf '%s' "$new_record_text" >"$record_path.new" \
        && mv "$record_path.new" "$record_path"; } \
        || report_problem "cannot write $record_path, so an extension that is later removed from the configuration can remain installed"
}

code serve-web \
    --host=0.0.0.0 --port="$port" \
    --accept-server-license-terms \
    --disable-telemetry \
    --connection-token-file="$token_file" \
    --commit-id="$commit" \
    --default-folder="$workspace" &
serve_web_pid=$!

# The log holds the output of the steps below, and not the output of
# VS Code, which has already started.
exec > >(tee -a "$log") 2> >(tee -a "$log" >&2)

# On VS Code 1.148.0, serve-web downloads the server of VS Code only when it
# receives a request. The program code-server of that server installs the
# extensions that serve-web uses.
server_cli=$HOME/.vscode/cli/serve-web/$commit/bin/code-server
token=$(cat "$token_file")
deadline=$((SECONDS + server_download_timeout_in_sec))
while [ ! -x "$server_cli" ] && [ "$SECONDS" -lt "$deadline" ]; do
    # When VS Code exits, the script exits without waiting until the
    # deadline, so that the container stops with VS Code.
    if ! kill -0 "$serve_web_pid" 2>/dev/null; then
        echo "normalbox: VS Code exited before its server was downloaded" >&2
        wait "$serve_web_pid" || exit
        # An exit before the download is a failure even with the status 0.
        exit 1
    fi
    # The URL goes through stdin, because the token must not appear in the
    # arguments of a process, which other users of the host can read.
    printf 'url = "http://127.0.0.1:%s/?tkn=%s"\n' "$port" "$token" \
        | curl -s -o /dev/null --max-time "$request_timeout_in_sec" --config - || true
    sleep 1
done

if [ -x "$server_cli" ]; then
    # The harness comes first, so that it can show the problems of
    # the other steps. On VS Code 1.148.0, a VSIX file replaces an installed
    # copy of the same version, so the copy of this image is used.
    "$server_cli" --install-extension "$harness" \
        || report_problem "cannot install the harness of normalbox"
    record_was_read=true
    if ! recorded_extension_ids=$(read_record); then
        report_problem "cannot read $record_path, so the extensions that the record lists were not removed"
        record_was_read=false
    fi
    remove_dropped_extensions "$recorded_extension_ids"
    # A record that was not read is not rewritten, because a rewrite would
    # drop the ids that it lists.
    if [ "$record_was_read" = true ]; then
        # The extensions are listed again, so that the record follows what is
        # installed after the removal. A recorded extension that could not be
        # uninstalled thus stays in the record, and the next start removes it.
        write_record "$(print_configured_extension_ids)"$'\n'"$(
            print_installed_recorded_extension_ids "$recorded_extension_ids")"
    fi
    for extension in $extensions; do
        "$server_cli" --install-extension "$extension" \
            || report_problem "cannot install $extension"
    done
else
    # VS Code must keep running when an extension is missing, because the
    # user can install the extension from VS Code.
    report_problem "the server of VS Code was not downloaded, so no extension was installed"
fi

wait "$serve_web_pid"
