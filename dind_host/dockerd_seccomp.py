#!/usr/bin/python3 -I
"""Starts dockerd under a seccomp filter that denies vsock, io_uring, keyrings and 32-bit ABIs."""

import errno
import os
import socket
import sys

import seccomp

_INT_MASK = 0xFFFFFFFF

# The filter covers only the native architecture, so a system call of the
# i386 or x32 ABI gets the default action for a foreign architecture,
# which ends the process. This also closes socketcall(2) of the i386 ABI,
# whose socket family seccomp cannot read.
syscall_filter = seccomp.SyscallFilter(defaction=seccomp.ALLOW)
# Setuid programs in containers must keep working. The process holds
# CAP_SYS_ADMIN in the RootlessKit user namespace, so the kernel accepts
# the filter without no_new_privs.
syscall_filter.set_attr(seccomp.Attr.CTL_NNP, 0)
# The family is an `int`, so the kernel reads only the lower 32 bits of the
# argument, but a filter sees all 64 bits (seccomp(2)). A comparison of
# all 64 bits would not match a family of vsock that has a set bit in the
# upper 32 bits, and the kernel would create the socket.
syscall_filter.add_rule(
    seccomp.ERRNO(errno.EAFNOSUPPORT),
    "socket",
    seccomp.Arg(0, seccomp.MASKED_EQ, _INT_MASK, socket.AF_VSOCK),
)
# IORING_OP_SOCKET creates a socket without the socket system call, so the
# rule above cannot see its family. ENOSYS is the error of a kernel that
# is built without io_uring.
for name in ("io_uring_setup", "io_uring_enter", "io_uring_register"):
    syscall_filter.add_rule(seccomp.ERRNO(errno.ENOSYS), name)
# The kernel keyring "is not namespaced" ("Significant syscalls blocked by
# the default profile" in "Seccomp security profiles for Docker" of the
# Docker documentation). A caller has the rights of the user of a key "if
# the key's user ID matches the caller's filesystem user ID"
# (keyrings(7)), and the containers of each daemon of 1 user have the same
# UIDs on the host. So a container of 1 daemon could read the keys of a
# container of another daemon.
for name in ("add_key", "request_key", "keyctl"):
    # XXX: runc does not document its handling of the error. The error
    # must be ENOSYS, because runc v1.5.3 creates a session keyring for
    # each container with keyctl, and starts the container without one
    # only after that error (`Init` in libcontainer/standard_init_linux.go).
    syscall_filter.add_rule(seccomp.ERRNO(errno.ENOSYS), name)
syscall_filter.load()
os.execvp("dockerd", ["dockerd", *sys.argv[1:]])
