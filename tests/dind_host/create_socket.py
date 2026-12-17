#!/usr/bin/python3 -I
"""Calls the system call `socket` with the family of the argument, and prints the outcome."""

import ctypes
import errno
import os
import socket
import sys

import seccomp

family = int(sys.argv[1])
libc = ctypes.CDLL(None, use_errno=True)
# The function `socket` of the C library takes the family as an `int`,
# which cannot hold the upper 32 bits of the argument.
number = seccomp.resolve_syscall(seccomp.Arch(), "socket")
fd = libc.syscall(number, ctypes.c_ulong(family), socket.SOCK_STREAM, 0)
if fd < 0:
    print(errno.errorcode[ctypes.get_errno()])
else:
    os.close(fd)
    print("created")
