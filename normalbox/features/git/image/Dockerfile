# check=skip=InvalidDefaultArgInFrom

ARG BASE
FROM ${BASE}

ARG USER
USER root

RUN --mount=type=bind,source=gitconfig,target=/tmp/normalbox/gitconfig \
    install -m 0644 /tmp/normalbox/gitconfig /etc/gitconfig

USER ${USER}
