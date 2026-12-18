#!/usr/bin/python3 -I
"""Calls the system call of the kernel keyrings that the argument names, and prints the outcome."""

import ctypes
import errno
import sys

import seccomp

# `KEY_SPEC_PROCESS_KEYRING` of keyctl(2). The kernel removes this keyring
# and its keys when the process ends.
_PROCESS_KEYRING = -2
# `KEYCTL_GET_KEYRING_ID` of keyctl(2).
_GET_KEYRING_ID = 0
# The value of the argument `create` of `KEYCTL_GET_KEYRING_ID` that makes
# the kernel create the keyring. Without it, the call fails when the
# process has no keyring yet.
_CREATE = 1
# The value of the destination keyring of request_key(2) that links the
# key to no keyring.
_NO_KEYRING = 0
_ARGUMENTS = {
    "add_key": (b"user", b"normalbox", b"payload", len(b"payload"), _PROCESS_KEYRING),
    "request_key": (b"user", b"normalbox", None, _NO_KEYRING),
    "keyctl": (_GET_KEYRING_ID, _PROCESS_KEYRING, _CREATE),
}

name = sys.argv[1]
libc = ctypes.CDLL(None, use_errno=True)
# glibc has no function for these system calls (add_key(2)).
number = seccomp.resolve_syscall(seccomp.Arch(), name)
if libc.syscall(number, *_ARGUMENTS[name]) < 0:
    print(errno.errorcode[ctypes.get_errno()])
else:
    print("called")
