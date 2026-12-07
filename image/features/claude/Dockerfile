# check=skip=InvalidDefaultArgInFrom

ARG BASE
FROM ${BASE}

ARG USER
USER root

# Docker fills an empty named volume from the image, including the owner, so
# these directories allow the Unix user of the container to write in the
# volume and in the mount point inside it.
RUN : "${USER:?}" \
    && group=$(id -gn "${USER}") \
    && install -d -o "${USER}" -g "${group}" -m 0755 \
        "/home/${USER}/.claude" \
        "/home/${USER}/.claude/projects"

# The Unix user of the container installs Claude Code, so that Claude Code
# can update itself.
USER ${USER}
RUN work_dir=$(mktemp -d) \
    # The configuration that the installer of Claude Code 2.1.337 writes holds
    # IDs that every container would share through the image.
    && export CLAUDE_CONFIG_DIR="${work_dir}/config" \
    && mkdir "${CLAUDE_CONFIG_DIR}" \
    && curl -fsSL --proto '=https' --proto-redir '=https' \
        -o "${work_dir}/install.sh" https://claude.ai/install.sh \
    && bash "${work_dir}/install.sh" \
    && "/home/${USER}/.local/bin/claude" --version \
    && rm -r "${work_dir}" \
    # The installer writes the directory of its downloads in ~/.claude
    # regardless of CLAUDE_CONFIG_DIR, and the volume must contain only the
    # files of normalbox.
    && rm -rf "/home/${USER}/.claude/downloads"
USER root

# The files come after the install, so that a change of the files does not
# install Claude Code again.
RUN --mount=type=bind,source=.claude.json,target=/tmp/normalbox/.claude.json \
    --mount=type=bind,source=settings.json,target=/tmp/normalbox/settings.json \
    group=$(id -gn "${USER}") \
    # The file holds the account data of the user, such as the email address,
    # so the mode prevents other Unix users from reading the file. Claude
    # Code 2.1.337 also writes the file with this mode.
    && install -o "${USER}" -g "${group}" -m 0600 /tmp/normalbox/.claude.json \
        "/home/${USER}/.claude/.claude.json" \
    && install -o "${USER}" -g "${group}" -m 0644 /tmp/normalbox/settings.json \
        "/home/${USER}/.claude/settings.json"

USER ${USER}
