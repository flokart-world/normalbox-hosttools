# check=skip=InvalidDefaultArgInFrom
# Adds the parts that every normalbox container needs to the image of a
# workspace. This layer comes from this repository and not from the
# workspace, so a workspace cannot change how the editor starts. It builds
# on the layers of the features, so that a change of the editor does not
# build them again.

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
        "/home/${USER}/.vscode" \
        "/home/${USER}/.vscode/cli" \
        "/home/${USER}/.vscode-server" \
    && install -d -o "${USER}" -g "${group}" -m 0700 "/home/${USER}/.ssh"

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
