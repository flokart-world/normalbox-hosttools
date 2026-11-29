import hashlib
import json
import unittest

from normalbox.seccomp import DOCKER_DEFAULT_PROFILE, build_profile

# The digest of the file of github.com/moby/profiles v0.3.0, which has no
# newline at the end.
DOCKER_DEFAULT_SHA256 = "6416b47770785a41ac59073cdc77d9fe98517df2799dc83ef207e622de3053f6"


def rules_for(profile, name):
    return [rule for rule in profile["syscalls"] if name in rule["names"]]


class BuildProfileTest(unittest.TestCase):
    def setUp(self):
        self.docker_default = json.loads(DOCKER_DEFAULT_PROFILE.read_text())
        self.profile = build_profile()

    def test_docker_default_is_kept_unchanged(self):
        # The copy has a newline at the end, because the pre-commit hook of
        # the repository requires one.
        content = DOCKER_DEFAULT_PROFILE.read_bytes().removesuffix(b"\n")
        digest = hashlib.sha256(content).hexdigest()
        self.assertEqual(digest, DOCKER_DEFAULT_SHA256)

    def test_denies_what_it_does_not_list(self):
        self.assertEqual(self.profile["defaultAction"], "SCMP_ACT_ERRNO")
        for name in ("io_uring_setup", "keyctl", "socketcall"):
            with self.subTest(name):
                self.assertEqual(rules_for(self.profile, name), [])

    def test_keeps_every_rule_of_docker_except_socketcall(self):
        docker_rules = self.docker_default["syscalls"]
        kept_rules = self.profile["syscalls"][: len(docker_rules)]
        for docker_rule, kept_rule in zip(docker_rules, kept_rules, strict=True):
            with self.subTest(docker_rule["names"][0]):
                self.assertEqual(
                    set(docker_rule["names"]) - set(kept_rule["names"]),
                    {"socketcall"} & set(docker_rule["names"]),
                )
                self.assertEqual({**kept_rule, "names": []}, {**docker_rule, "names": []})

    def test_adds_3_rules_after_the_rules_of_docker(self):
        added = self.profile["syscalls"][len(self.docker_default["syscalls"]) :]
        self.assertEqual(
            [rule["names"] for rule in added], [["clone"], ["unshare"], ["personality"]]
        )

    def test_denies_the_namespaces_that_the_sandbox_does_not_need(self):
        # NEWNS, NEWCGROUP, NEWUTS and NEWIPC, and also NEWTIME for unshare.
        for name, denied in (("clone", 0x0E020000), ("unshare", 0x0E020080)):
            with self.subTest(name):
                added = [
                    rule
                    for rule in rules_for(self.profile, name)
                    if "includes" not in rule and "excludes" not in rule
                ]
                self.assertEqual(
                    [rule["args"] for rule in added],
                    [[{"index": 0, "value": denied, "valueTwo": 0, "op": "SCMP_CMP_MASKED_EQ"}]],
                )

    def test_allows_turning_off_address_space_randomization(self):
        values = {rule["args"][0]["value"] for rule in rules_for(self.profile, "personality")}
        self.assertIn(0x40000, values)


if __name__ == "__main__":
    unittest.main()
