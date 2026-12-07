# check=skip=InvalidDefaultArgInFrom

# This layer comes from this repository and not from the workspace, so that a
# workspace cannot change how the app starts. It builds on the layers of the
# features, so that a change of the host tools does not build them again.
ARG BASE
FROM ${BASE}

ARG USER
# Not UID, because bash sets UID itself and ignores a value from the
# environment.
ARG HOST_UID
USER root

# The box writes the bind mount of the workspace and reads the files that
# only the Unix user of the host can read, such as the token, so the Unix
# user of the container must have the uid of the Unix user of the host.
RUN : "${USER:?}" "${HOST_UID:?}" \
    && if ! uid=$(id -u "${USER}"); then \
        echo "normalbox: the image has no user ${USER}" >&2; \
        exit 1; \
    fi \
    && if [ "${uid}" != "${HOST_UID}" ]; then \
        echo "normalbox: user ${USER} of the image has uid ${uid}," \
            "but the Unix user of the host has uid ${HOST_UID}." \
            "Give user ${USER} uid ${HOST_UID} in .normalbox/Dockerfile." >&2; \
        exit 1; \
    fi

COPY entrypoint.sh /usr/local/lib/normalbox/entrypoint.sh

USER ${USER}
ENTRYPOINT ["/usr/local/lib/normalbox/entrypoint.sh"]
