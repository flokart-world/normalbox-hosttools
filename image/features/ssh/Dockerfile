# check=skip=InvalidDefaultArgInFrom
# Adds the directory ~/.ssh to the image of the container, for the feature ssh.

# BASE has no default value, because the host tools always give it. The skip
# of the check on the first line is safe, because a build without BASE fails
# at FROM.
ARG BASE
FROM ${BASE}

ARG USER
USER root

# Docker fills an empty named volume from the image, including the owner and
# the mode. Without this directory, the volume of ~/.ssh would belong to root,
# and the user could not write there. The mode is the mode that ssh-keygen of
# OpenSSH gives the directory.
RUN : "${USER:?}" \
    && group=$(id -gn "${USER}") \
    && install -d -o "${USER}" -g "${group}" -m 0700 "/home/${USER}/.ssh"

USER ${USER}
