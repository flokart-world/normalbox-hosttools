import hashlib
import json
import unittest

from normalbox.seccomp import DOCKER_DEFAULT_PROFILE, build_box_profile, build_builder_profile

# The digest of the file of github.com/moby/profiles v0.3.0, which has no
# newline at the end.
DOCKER_DEFAULT_SHA256 = "6416b47770785a41ac59073cdc77d9fe98517df2799dc83ef207e622de3053f6"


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

    def test_keeps_every_rule_of_docker(self):
        docker_rules = self.docker_default["syscalls"]
        self.assertEqual(self.profile["syscalls"][: len(docker_rules)], docker_rules)

    def test_keeps_only_the_native_abi_of_each_architecture(self):
        self.assertEqual(
            self.profile["archMap"],
            [
                {"architecture": arch["architecture"], "subArchitectures": None}
                for arch in self.docker_default["archMap"]
            ],
        )

    def test_adds_3_rules_after_the_rules_of_docker(self):
        added = self.profile["syscalls"][len(self.docker_default["syscalls"]) :]
        self.assertEqual(
            [rule["names"] for rule in added], [["clone"], ["unshare"], ["personality"]]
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
