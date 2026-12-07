# check=skip=InvalidDefaultArgInFrom

ARG BASE
FROM ${BASE}

ARG USER
USER root

# Docker fills an empty named volume from the image, including the owner and
# the mode, so this directory allows the Unix user of the container to
# write in the volume.
RUN : "${USER:?}" \
    && group=$(id -gn "${USER}") \
    # The mode is the one that ssh-keygen of OpenSSH gives the directory.
    && install -d -o "${USER}" -g "${group}" -m 0700 "/home/${USER}/.ssh"

USER ${USER}
