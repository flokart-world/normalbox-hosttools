# check=skip=InvalidDefaultArgInFrom
# Adds the parts that every normalbox container needs to the image of a
# workspace. This layer comes from this repository and not from the
# workspace, so a workspace cannot change how the editor starts. It builds
# on the layers of the features, so that a change of the host tools does not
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

# Without this directory, Docker would create it for root because of the bind
# mounts of the files of SSH inside it, and the user could not write there.
RUN group=$(id -gn "${USER}") \
    && install -d -o "${USER}" -g "${group}" -m 0700 "/home/${USER}/.ssh"

COPY entrypoint.sh /usr/local/lib/normalbox/entrypoint.sh

USER ${USER}
ENTRYPOINT ["/usr/local/lib/normalbox/entrypoint.sh"]
