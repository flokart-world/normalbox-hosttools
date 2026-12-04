# check=skip=InvalidDefaultArgInFrom
# Adds the parts that every normalbox container needs to the image of a
# workspace. This layer comes from this repository and not from the
# workspace, so a workspace cannot change how the editor starts.

# BASE has no default value, because no image can replace the base image of
# an unknown workspace. The skip of the check on the first line is safe,
# because a build without BASE fails at FROM.
ARG BASE
FROM ${BASE}

ARG USER
# Not UID, because bash sets UID itself and ignores a value from the
# environment.
ARG HOST_UID
USER root

# The box writes the bind mount of the workspace and reads the files that
# only the host user can read, such as the token, so the user must have the
# uid of the host user.
RUN : "${USER:?}" "${HOST_UID:?}" \
    && if ! uid=$(id -u "${USER}"); then \
        echo "normalbox: the image has no user ${USER}" >&2; \
        exit 1; \
    fi \
    && if [ "${uid}" != "${HOST_UID}" ]; then \
        echo "normalbox: user ${USER} of the image has uid ${uid}," \
            "but the host user has uid ${HOST_UID}." \
            "Give the user uid ${HOST_UID} in .normalbox/Dockerfile." >&2; \
        exit 1; \
    fi

# Docker fills an empty named volume from the image, including the owner.
# Without these directories, the volumes and the mount points inside them
# would belong to root, and the user could not write there.
RUN group=$(id -gn "${USER}") \
    && install -d -o "${USER}" -g "${group}" -m 0755 \
        "/home/${USER}/.claude" \
        "/home/${USER}/.claude/projects" \
        "/home/${USER}/.vscode" \
        "/home/${USER}/.vscode/cli" \
        "/home/${USER}/.vscode-server" \
    && install -d -o "${USER}" -g "${group}" -m 0700 "/home/${USER}/.ssh"

# With copyOnSelect on, Claude Code 2.1.335 copies when the mouse button is
# released. Chromium refuses that write when the button was pressed more
# than 5 seconds before (kActivationLifespan,
# https://chromium.googlesource.com/chromium/src/+/34405967ec5e88b04d0374c76af145717674aabc/third_party/blink/public/common/frame/user_activation_state.h#23).
# With copyOnSelect off, ctrl+c copies. The mode is 0600 because Claude Code
# 2.1.335 writes the file with that mode.
RUN group=$(id -gn "${USER}") \
    && printf '{\n  "copyOnSelect": false\n}\n' \
    | install -o "${USER}" -g "${group}" -m 0600 /dev/stdin \
        "/home/${USER}/.claude/.claude.json"

COPY entrypoint.sh /usr/local/lib/normalbox/entrypoint.sh
COPY --from=harness harness.vsix /usr/local/lib/normalbox/harness.vsix
ARG HARNESS_ID
ENV NORMALBOX_HARNESS_ID=${HARNESS_ID}

ARG VSCODE_COMMIT
ARG VSCODE_CLI_URL
ARG VSCODE_CLI_SHA256
RUN : "${VSCODE_COMMIT:?}" "${VSCODE_CLI_URL:?}" "${VSCODE_CLI_SHA256:?}" \
    && curl -fsSL --proto '=https' --proto-redir '=https' \
        -o /tmp/vscode-cli.tgz "${VSCODE_CLI_URL}" \
    && if ! echo "${VSCODE_CLI_SHA256}  /tmp/vscode-cli.tgz" | sha256sum -c -; then \
        echo "normalbox: the CLI of VS Code ${VSCODE_COMMIT} does not have the hash" \
            "that the update service gave" >&2; \
        exit 1; \
    fi \
    && tar -xzf /tmp/vscode-cli.tgz -C /usr/local/bin code \
    && rm /tmp/vscode-cli.tgz
# The CLI and the server must use the same commit.
ENV NORMALBOX_COMMIT=${VSCODE_COMMIT}

USER ${USER}
ENTRYPOINT ["/usr/local/lib/normalbox/entrypoint.sh"]
