"""Builds the seccomp profiles of the box and of the builder.

Each profile is the default profile of Docker with the changes below. That
profile allows only the system calls that it lists, so a system call that
a later kernel adds stays denied.

`docker-default.json` of this package is the following file, with a
newline added at the end. The content is kept unchanged otherwise, so that a new version can
replace it as a whole:
https://github.com/moby/moby/blob/54cd494d0b39abfc7a958fcc876f706271f8b909/vendor/github.com/moby/profiles/seccomp/default.json
It is github.com/moby/profiles v0.3.0, as Docker Engine v29.10.1 vendors it.
`LICENSE` of this package is the license of the file, from the same directory of
that commit.
"""

import copy
import json
from pathlib import Path

DOCKER_DEFAULT_PROFILE = Path(__file__).parent / "docker-default.json"

# The values of linux/sched.h, linux/personality.h and asm-generic/errno.h.
_CLONE_NEWTIME = 0x00000080
_CLONE_NEWNS = 0x00020000
_CLONE_NEWCGROUP = 0x02000000
_CLONE_NEWUTS = 0x04000000
_CLONE_NEWIPC = 0x08000000
_ADDR_NO_RANDOMIZE = 0x00040000
_ENOSYS = 38

# The namespaces that the box must not create. The other namespaces, user,
# PID and network, are allowed, because the sandbox of Chromium needs them.
# Chromium 156.0.8078.114 of Debian 13 ran its sandbox in a box with this
# profile, and stopped with "No usable sandbox" under the default profile.
_DENIED_CLONE_NAMESPACES = _CLONE_NEWNS | _CLONE_NEWCGROUP | _CLONE_NEWUTS | _CLONE_NEWIPC
# clone takes CLONE_NEWTIME only in clone3, and the low byte of its flags is
# the signal at exit, so only unshare has the flag in the mask.
_DENIED_UNSHARE_NAMESPACES = _DENIED_CLONE_NAMESPACES | _CLONE_NEWTIME


def _build_namespace_rule(*, name: str, denied_namespace_mask: int) -> dict:
    return {
        "names": [name],
        "action": "SCMP_ACT_ALLOW",
        "args": [
            {"index": 0, "value": denied_namespace_mask, "valueTwo": 0, "op": "SCMP_CMP_MASKED_EQ"}
        ],
        "comment": "normalbox: the sandbox of Chromium needs user, PID and network namespaces.",
    }


_ADDED_RULES = [
    _build_namespace_rule(name="clone", denied_namespace_mask=_DENIED_CLONE_NAMESPACES),
    _build_namespace_rule(name="unshare", denied_namespace_mask=_DENIED_UNSHARE_NAMESPACES),
    {
        "names": ["personality"],
        "action": "SCMP_ACT_ALLOW",
        "args": [{"index": 0, "value": _ADDR_NO_RANDOMIZE, "op": "SCMP_CMP_EQ"}],
        # lldb 19.1.7 stopped with "personality set failed" under the
        # default profile, and ran with this rule.
        "comment": "normalbox: lldb starts the debugged process without randomization.",
    },
]


# The system calls that rootless BuildKit needs and that the default profile
# of Docker denies to the container of the builder, or allows to it only
# with some arguments.
# For each of them, BuildKit v0.35.1 did not start or did not run a build
# step with a profile that lacked it.
_BUILDER_SYSCALLS = [
    "clone",
    "mount",
    "pivot_root",
    "sethostname",
    "setns",
    "umount2",
    "unshare",
]

# The kernel keyring is not namespaced ("Significant syscalls blocked by
# the default profile" in "Seccomp security profiles for Docker" of the
# Docker documentation), so no process of the builder may call keyctl.
# The error must be ENOSYS, because runc v1.5.2 creates a session keyring
# for each build step with keyctl, and starts the build step without one
# only after that error (`Init` in libcontainer/standard_init_linux.go).
# The option `--no-new-keyring` of runc also starts a container without a
# session keyring of its own (man/runc-run.8.md).
_BUILDER_KEYCTL_RULE = {"names": ["keyctl"], "action": "SCMP_ACT_ERRNO", "errnoRet": _ENOSYS}


def _load_native_profile() -> dict:
    profile = json.loads(DOCKER_DEFAULT_PROFILE.read_text())
    # The rules of socket deny AF_VSOCK. libseccomp 2.6.0 also applies them
    # to socketcall(SYS_SOCKET) of the 32-bit ABIs of x86 and MIPS and of
    # the 31-bit ABI of s390, but replaces the check of the family with the
    # check of SYS_SOCKET (abi_rule_add in src/syscalls.c), because
    # socketcall passes the family through a pointer. Neither the box nor
    # the builder needs an ABI other than the native one, so the profile
    # keeps only the native ABI of each architecture.
    #
    # FIXME: The 64-bit ABI of s390x also has socketcall, and libseccomp
    # converts the rules in the same way there. So the profile does not
    # prevent the creation of an AF_VSOCK socket on s390x.
    profile["archMap"] = [{**arch, "subArchitectures": None} for arch in profile["archMap"]]
    return profile


def build_box_profile() -> dict:
    profile = _load_native_profile()
    profile["syscalls"] += copy.deepcopy(_ADDED_RULES)
    return profile


def build_builder_profile() -> dict:
    profile = _load_native_profile()
    profile["syscalls"].append({"names": list(_BUILDER_SYSCALLS), "action": "SCMP_ACT_ALLOW"})
    profile["syscalls"].append(copy.deepcopy(_BUILDER_KEYCTL_RULE))
    return profile
