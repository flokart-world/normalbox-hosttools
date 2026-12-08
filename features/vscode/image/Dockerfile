# check=skip=InvalidDefaultArgInFrom

ARG BASE
FROM ${BASE}

ARG USER
USER root

# Docker fills an empty named volume from the image, including the owner, so
# these directories allow the Unix user of the container to write in the
# volumes and in the mount points inside them.
RUN : "${USER:?}" \
    && group=$(id -gn "${USER}") \
    && install -d -o "${USER}" -g "${group}" -m 0755 \
        "/home/${USER}/.vscode" \
        "/home/${USER}/.vscode/cli" \
        "/home/${USER}/.vscode-server"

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
ENV NORMALBOX_VSCODE_COMMIT=${VSCODE_COMMIT}

# The harness comes after the CLI, so that a change of the settings in the
# flavor does not download the CLI again.
COPY harness.vsix /usr/local/lib/normalbox/vscode/harness.vsix
ARG HARNESS_ID
ENV NORMALBOX_VSCODE_HARNESS_ID=${HARNESS_ID}

COPY --chmod=0755 app.sh /usr/local/lib/normalbox/vscode/app.sh

USER ${USER}
