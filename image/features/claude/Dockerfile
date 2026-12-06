# check=skip=InvalidDefaultArgInFrom
# Adds Claude Code to the image of the container, for the feature claude.

# BASE has no default value, because the host tools always give it. The skip
# of the check on the first line is safe, because a build without BASE fails
# at FROM.
ARG BASE
FROM ${BASE}

ARG USER
USER root

# Docker fills an empty named volume from the image, including the owner.
# Without these directories, the volume and the mount point inside it would
# belong to root, and the user could not write there.
RUN : "${USER:?}" \
    && group=$(id -gn "${USER}") \
    && install -d -o "${USER}" -g "${group}" -m 0755 \
        "/home/${USER}/.claude" \
        "/home/${USER}/.claude/projects"

# The user installs Claude Code, so that it can update itself. The files
# that the installer of Claude Code 2.1.337 writes are not left in the volume
# of ~/.claude, because the configuration among them holds IDs that each
# container would share. The installer writes its downloads in ~/.claude
# regardless of CLAUDE_CONFIG_DIR, so the step removes them after the install.
USER ${USER}
RUN work_dir=$(mktemp -d) \
    && export CLAUDE_CONFIG_DIR="${work_dir}/config" \
    && mkdir "${CLAUDE_CONFIG_DIR}" \
    && curl -fsSL --proto '=https' --proto-redir '=https' \
        -o "${work_dir}/install.sh" https://claude.ai/install.sh \
    && bash "${work_dir}/install.sh" \
    && "/home/${USER}/.local/bin/claude" --version \
    && rm -r "${work_dir}" \
    && rm -rf "/home/${USER}/.claude/downloads"
USER root

# The files come after the install, so that a change of the files does not
# install Claude Code again. The mode of .claude.json is 0600 because Claude
# Code 2.1.335 writes the file with that mode.
RUN --mount=type=bind,source=.claude.json,target=/tmp/normalbox/.claude.json \
    --mount=type=bind,source=settings.json,target=/tmp/normalbox/settings.json \
    group=$(id -gn "${USER}") \
    && install -o "${USER}" -g "${group}" -m 0600 /tmp/normalbox/.claude.json \
        "/home/${USER}/.claude/.claude.json" \
    && install -o "${USER}" -g "${group}" -m 0644 /tmp/normalbox/settings.json \
        "/home/${USER}/.claude/settings.json"

USER ${USER}
