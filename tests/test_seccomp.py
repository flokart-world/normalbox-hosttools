import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from normalbox.container_runtime import CONTAINER_RUNTIME
from normalbox.seccomp import DOCKER_DEFAULT_PROFILE, build_box_profile, build_builder_profile
from tests.docker_fixtures import run_docker

# The digest of the file of github.com/moby/profiles v0.3.0, which has no
# newline at the end.
DOCKER_DEFAULT_SHA256 = "6416b47770785a41ac59073cdc77d9fe98517df2799dc83ef207e622de3053f6"


DOCKER_NETLINK_RULE = {
    "names": ["socket"],
    "action": "SCMP_ACT_ALLOW",
    "args": [{"index": 0, "value": 16, "op": "SCMP_CMP_EQ"}],
}


def rules_for(*, profile, name):
    return [rule for rule in profile["syscalls"] if name in rule["names"]]


class BuildProfileTest(unittest.TestCase):
    def setUp(self):
        self.docker_default = json.loads(DOCKER_DEFAULT_PROFILE.read_text())
        self.profile = build_box_profile()

    def test_docker_default_is_kept_unchanged(self):
        # The copy has a newline at the end, because the pre-commit hook of
        # the repository requires one.
        content = DOCKER_DEFAULT_PROFILE.read_bytes().removesuffix(b"\n")
        digest = hashlib.sha256(content).hexdigest()
        self.assertEqual(digest, DOCKER_DEFAULT_SHA256)

    def test_denies_what_it_does_not_list(self):
        self.assertEqual(self.profile["defaultAction"], "SCMP_ACT_ERRNO")
        for name in ("io_uring_setup", "keyctl"):
            with self.subTest(name):
                self.assertEqual(rules_for(profile=self.profile, name=name), [])

    def test_keeps_every_rule_of_docker_except_the_rule_of_netlink(self):
        docker_rules = self.docker_default["syscalls"]
        kept = [rule for rule in docker_rules if rule != DOCKER_NETLINK_RULE]
        self.assertEqual(len(kept), len(docker_rules) - 1)
        self.assertEqual(
            [rule for rule in self.profile["syscalls"] if rule in docker_rules],
            kept,
        )

    def test_refuses_a_netlink_socket_of_the_audit_system(self):
        # 16 is AF_NETLINK and 9 is NETLINK_AUDIT. 93 is EPROTONOSUPPORT.
        family = {"index": 0, "value": 16, "op": "SCMP_CMP_EQ"}
        rules = [
            {key: value for key, value in rule.items() if key != "comment"}
            for rule in rules_for(profile=self.profile, name="socket")
            if family in rule["args"]
        ]
        self.assertEqual(
            rules,
            [
                {
                    "names": ["socket"],
                    "action": "SCMP_ACT_ALLOW",
                    "args": [family, {"index": 2, "value": 9, "op": "SCMP_CMP_NE"}],
                },
                {
                    "names": ["socket"],
                    "action": "SCMP_ACT_ERRNO",
                    "args": [family, {"index": 2, "value": 9, "op": "SCMP_CMP_EQ"}],
                    "errnoRet": 93,
                },
            ],
        )

    def test_keeps_only_the_native_abi_of_each_architecture(self):
        self.assertEqual(
            self.profile["archMap"],
            [
                {"architecture": arch["architecture"], "subArchitectures": None}
                for arch in self.docker_default["archMap"]
            ],
        )

    def test_adds_4_rules_after_the_rules_of_docker(self):
        added = self.profile["syscalls"][len(self.docker_default["syscalls"]) :]
        self.assertEqual(
            [rule["names"] for rule in added],
            [["clone"], ["unshare"], ["personality"], ["socket"]],
        )

    def test_denies_the_namespaces_that_the_sandbox_does_not_need(self):
        # NEWNS, NEWCGROUP, NEWUTS and NEWIPC, and also NEWTIME for unshare.
        for name, denied_namespace_mask in (("clone", 0x0E020000), ("unshare", 0x0E020080)):
            with self.subTest(name):
                added = [
                    rule
                    for rule in rules_for(profile=self.profile, name=name)
                    if "includes" not in rule and "excludes" not in rule
                ]
                self.assertEqual(
                    [rule["args"] for rule in added],
                    [
                        [
                            {
                                "index": 0,
                                "value": denied_namespace_mask,
                                "valueTwo": 0,
                                "op": "SCMP_CMP_MASKED_EQ",
                            }
                        ]
                    ],
                )

    def test_allows_turning_off_address_space_randomization(self):
        values = {
            rule["args"][0]["value"] for rule in rules_for(profile=self.profile, name="personality")
        }
        self.assertIn(0x40000, values)


# 0 is NETLINK_ROUTE and 9 is NETLINK_AUDIT.
_NETLINK_SOCKET_SCRIPT = """
import errno, socket
for protocol in (0, 9):
    try:
        socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, protocol).close()
        print(protocol, "created")
    except OSError as error:
        print(protocol, errno.errorcode[error.errno])
"""


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run containers with Docker and the network",
)
class BoxProfileInContainerTest(unittest.TestCase):
    def test_only_the_netlink_socket_of_the_audit_system_fails(self):
        profile = Path(self.enterContext(tempfile.TemporaryDirectory())) / "seccomp.json"
        profile.write_text(json.dumps(build_box_profile()))
        result = run_docker(
            "run",
            "--rm",
            "-i",
            "--runtime",
            CONTAINER_RUNTIME,
            "--security-opt",
            f"seccomp={profile}",
            "python:3-alpine",
            "python",
            "-",
            input_text=_NETLINK_SOCKET_SCRIPT,
        )
        self.assertEqual(result.stdout, "0 created\n9 EPROTONOSUPPORT\n")


class BuildBuilderProfileTest(unittest.TestCase):
    def setUp(self):
        self.docker_default = json.loads(DOCKER_DEFAULT_PROFILE.read_text())
        self.profile = build_builder_profile()

    def test_keeps_only_the_native_abi_of_each_architecture(self):
        self.assertEqual(self.profile["archMap"], build_box_profile()["archMap"])

    def test_adds_its_rules_after_the_rules_of_docker(self):
        docker_rules = self.docker_default["syscalls"]
        self.assertEqual(self.profile["defaultAction"], "SCMP_ACT_ERRNO")
        self.assertEqual(
            self.profile["syscalls"],
            [
                *docker_rules,
                {
                    "names": [
                        "clone",
                        "mount",
                        "pivot_root",
                        "sethostname",
                        "setns",
                        "umount2",
                        "unshare",
                    ],
                    "action": "SCMP_ACT_ALLOW",
                },
                # 38 is ENOSYS of asm-generic/errno.h.
                {"names": ["keyctl"], "action": "SCMP_ACT_ERRNO", "errnoRet": 38},
            ],
        )

    def test_each_call_returns_a_profile_of_its_own(self):
        build_builder_profile()["syscalls"][-1]["names"].append("bpf")
        self.assertEqual(build_builder_profile(), self.profile)


if __name__ == "__main__":
    unittest.main()
