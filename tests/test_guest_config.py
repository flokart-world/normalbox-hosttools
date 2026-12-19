import sys
import unittest
from dataclasses import fields

from normalbox.errors import CommandError
from normalbox.guest_config import (
    GuestConfig,
    UpstreamProxyToken,
    WorkspaceProxyToken,
    parse_guest_config,
)
from tests.yaml_fixtures import yaml_document


class ParseGuestConfigTest(unittest.TestCase):
    def test_empty_file_gives_defaults(self):
        self.assertEqual(parse_guest_config(b""), GuestConfig())

    def test_null_values_give_defaults(self):
        null_values = {config_field.name: None for config_field in fields(GuestConfig)}
        self.assertEqual(parse_guest_config(yaml_document(null_values)), GuestConfig())

    def test_missing_keys_give_defaults(self):
        self.assertEqual(
            parse_guest_config(yaml_document({"features": ["dind"]})),
            GuestConfig(features=frozenset({"dind"})),
        )

    def test_parses_every_key(self):
        config = parse_guest_config(
            yaml_document(
                {
                    "user": "dev",
                    "env": {
                        "DATABASE_URL": "postgres://localhost/db",
                        "NGINX_TOKEN": {"from": "proxy_token"},
                        "RXKV_TOKEN": {"from": {"proxy_token": "rxkv"}},
                        "TEMPLATE_LOOKALIKE": "{from: proxy_token}",
                    },
                    "features": ["claude", "dind"],
                    "upstreams": ["gitlab", "rxkv"],
                }
            ),
        )
        self.assertEqual(config.user, "dev")
        self.assertEqual(
            config.env,
            {
                "DATABASE_URL": "postgres://localhost/db",
                "NGINX_TOKEN": WorkspaceProxyToken(),
                "RXKV_TOKEN": UpstreamProxyToken("rxkv"),
                "TEMPLATE_LOOKALIKE": "{from: proxy_token}",
            },
        )
        self.assertEqual(config.features, frozenset({"claude", "dind"}))
        self.assertEqual(config.upstreams, ("gitlab", "rxkv"))

    def test_env_is_read_only(self):
        for config in (
            parse_guest_config(yaml_document({"env": {"A": "x"}})),
            GuestConfig(env={"A": "x"}),
        ):
            with self.subTest(config), self.assertRaises(TypeError):
                config.env["A"] = "y"

    def test_env_is_copied(self):
        source = {"A": "x"}
        config = GuestConfig(env=source)
        source["A"] = "y"
        self.assertEqual(config.env["A"], "x")

    def test_errors_of_the_yaml_library_are_reported(self):
        # These inputs make safe_load raise errors of several types, and
        # each one must reach the user as a CommandError.
        cases = {
            "python tag": b"env: !!python/object/apply:os.system ['id']\n",
            "unhashable key": b"? [a]\n: 1\n",
            "int tag": b"user: !!int x\n",
            "bool tag": b"user: !!bool x\n",
            "timestamp tag": b"env:\n  A: !!timestamp x\n",
            "invalid date": b"user: 2020-99-99\n",
            "long integer": b"user: " + b"9" * (sys.get_int_max_str_digits() + 1) + b"\n",
        }
        for label, data in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, "not valid YAML"):
                parse_guest_config(data)

    def test_rejects_invalid_configs(self):
        # Each case names text that this project writes for the rule of that
        # case, so a case cannot pass by failing elsewhere.
        cases = {
            "unknown key": (yaml_document({"mounts": ["/"]}), "unknown keys: 'mounts'"),
            "old dind key": (yaml_document({"dind": True}), "unknown keys: 'dind'"),
            "control character in unknown key": (
                yaml_document({"\x1b[2Kx": 1}),
                r"unknown keys: '\\x1b\[2Kx'",
            ),
            "not a mapping": (yaml_document(["a"]), "must be a mapping"),
            "not utf-8": (b"user: \xff\n", "not UTF-8"),
            "user with slash": (yaml_document({"user": "../root"}), "user must be"),
            "user with trailing newline": (yaml_document({"user": "dev\n"}), "user must be"),
            "env not a mapping": (yaml_document({"env": ["A"]}), "env must be a mapping"),
            "env name null": (b"env: {~: x}\n", "name of type NoneType"),
            "env name starting with a digit": (
                yaml_document({"env": {"1A": "x"}}),
                "invalid name: '1A'",
            ),
            "env name with space": (yaml_document({"env": {"A B": "x"}}), "invalid name"),
            "long env name": (
                yaml_document({"env": {"1" * 2000: "x"}}),
                r"invalid name: '1{1000}' and 1000 more character\(s\)$",
            ),
            "env name with trailing newline": (
                yaml_document({"env": {"A\n": "x"}}),
                "invalid name",
            ),
            "env value null": (
                yaml_document({"env": {"A": None}}),
                "env A must be a quoted string",
            ),
            "env value list": (
                yaml_document({"env": {"A": ["x"]}}),
                "env A must be a quoted string",
            ),
            "unquoted number": (b"env:\n  PORT: 5432\n", "env PORT must be a quoted string"),
            "unquoted boolean": (b"env:\n  FLAG: yes\n", "env FLAG must be a quoted string"),
            "set tag": (b"env:\n  A: !!set {a}\n", "env A must be a quoted string"),
            "newline in value": (yaml_document({"env": {"A": "x\ny"}}), "NUL or a newline"),
            "NUL in value": (yaml_document({"env": {"A": "x\x00y"}}), "NUL or a newline"),
            "unknown source": (
                yaml_document({"env": {"A": {"from": "host_env"}}, "upstreams": ["gitlab"]}),
                "^'from' of env A must be 'proxy_token' or a mapping with only 'proxy_token'$",
            ),
            "source not a string": (
                yaml_document({"env": {"A": {"from": ["x"]}}}),
                "'from' of env A must be 'proxy_token' or",
            ),
            "unknown source in a mapping": (
                yaml_document({"env": {"A": {"from": {"host_env": "HOME"}}}}),
                "'from' of env A must be 'proxy_token' or",
            ),
            "extra key in a source mapping": (
                yaml_document(
                    {
                        "env": {"A": {"from": {"proxy_token": "gitlab", "x": 1}}},
                        "upstreams": ["gitlab"],
                    }
                ),
                "'from' of env A must be 'proxy_token' or",
            ),
            "upstream of a proxy token not a string": (
                yaml_document({"env": {"A": {"from": {"proxy_token": ["gitlab"]}}}}),
                "'proxy_token' in 'from' of env A must be the name of an upstream",
            ),
            "upstream of a proxy token as null": (
                yaml_document({"env": {"A": {"from": {"proxy_token": None}}}}),
                "'proxy_token' in 'from' of env A must be the name of an upstream",
            ),
            "invalid upstream of a proxy token": (
                yaml_document({"env": {"A": {"from": {"proxy_token": "Git_Lab"}}}}),
                "'proxy_token' in 'from' of env A must be the name of an upstream, which has 1",
            ),
            "proxy token of an upstream that upstreams does not list": (
                yaml_document(
                    {"env": {"A": {"from": {"proxy_token": "rxkv"}}}, "upstreams": ["gitlab"]}
                ),
                "^env A takes the proxy token of the upstream rxkv,"
                " but upstreams does not list it$",
            ),
            "extra key in source": (
                yaml_document({"env": {"A": {"from": "proxy_token", "name": "HOME"}}}),
                "only 'from'",
            ),
            "proxy token without upstreams": (
                yaml_document({"env": {"A": {"from": "proxy_token"}}}),
                "^env A takes 'from: proxy_token', but upstreams is empty$",
            ),
            "extensions": (yaml_document({"extensions": ["a.b"]}), "unknown keys: 'extensions'"),
            "features not a list": (yaml_document({"features": "dind"}), "features must be a list"),
            "feature twice": (yaml_document({"features": ["dind", "dind"]}), "twice"),
            "upstream with dot": (yaml_document({"upstreams": ["gitlab.com"]}), "invalid item"),
            "upstream ending with a hyphen": (
                yaml_document({"upstreams": ["gitlab-"]}),
                "invalid item: 'gitlab-'. An item must have 1 to 63 .* must not start or end",
            ),
            "upstream twice": (yaml_document({"upstreams": ["gitlab", "gitlab"]}), "twice"),
            "long feature twice": (
                yaml_document({"features": ["x" * 2000, "x" * 2000]}),
                r"features has 'x{1000}' and 1000 more character\(s\) twice$",
            ),
            "long upstream": (
                yaml_document({"upstreams": ["-" * 2000]}),
                r"invalid item: '-{1000}' and 1000 more character\(s\)\. An item must have",
            ),
        }
        for label, (data, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                parse_guest_config(data)

    def test_rejects_an_alias(self):
        with self.assertRaisesRegex(CommandError, "^config.yaml must not have an alias$"):
            parse_guest_config(b'env:\n  A: &value "x"\n  B: *value\n')

    def test_rejects_mappings_that_merge_aliases_before_safe_load_constructs_them(self):
        # Each level doubles the keys that safe_load would copy, so 40
        # levels would be about 2**40 copies.
        levels = ["x0: &m0 {k: v}"] + [
            f"x{level}: &m{level} {{<<: [*m{level - 1}, *m{level - 1}]}}" for level in range(1, 40)
        ]
        with self.assertRaisesRegex(CommandError, "must not have an alias"):
            parse_guest_config("\n".join(levels).encode())

    def test_accepts_8_levels_and_rejects_9_levels(self):
        # The sequence of `features` is the level 2.
        with self.assertRaisesRegex(CommandError, "^features has an item of type list$"):
            parse_guest_config(b"features: " + b"[" * 7 + b"]" * 7 + b"\n")
        cases = {
            "sequences": b"features: " + b"[" * 8 + b"]" * 8 + b"\n",
            "mappings": b"env: " + b"{a: " * 8 + b"x" + b"}" * 8 + b"\n",
        }
        for label, data in cases.items():
            with (
                self.subTest(label),
                self.assertRaisesRegex(
                    CommandError, "^config.yaml must not nest more than 8 levels$"
                ),
            ):
                parse_guest_config(data)

    def test_the_levels_that_have_ended_do_not_count(self):
        cases = {
            "sequences": b"features: [" + b"[], " * 9 + b"]\n",
            "mappings": b"features: [" + b"{}, " * 9 + b"]\n",
        }
        for label, data in cases.items():
            with (
                self.subTest(label),
                self.assertRaisesRegex(CommandError, "^features has an item of type"),
            ):
                parse_guest_config(data)

    def test_rejects_the_level_9_before_the_parser_reads_the_rest(self):
        # The sequences have no end, so the parser reports an error when it
        # reads the whole input.
        with self.assertRaisesRegex(CommandError, "must not nest more than 8 levels"):
            parse_guest_config(b"features: " + b"[" * 8 + b"\n")

    def test_accepts_an_anchor_that_no_alias_names(self):
        self.assertEqual(parse_guest_config(b"user: &name dev\n"), GuestConfig(user="dev"))


if __name__ == "__main__":
    unittest.main()
