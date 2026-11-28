import sys
import unittest

from normalbox.config import Config, Feature, GeneratedSource, parse_config
from normalbox.errors import CommandError


class ParseConfigTest(unittest.TestCase):
    def test_empty_file_gives_defaults(self):
        self.assertEqual(parse_config(b""), Config())

    def test_null_values_give_defaults(self):
        self.assertEqual(
            parse_config(b"user:\nenv:\nextensions:\nfeatures:\nupstreams:\n"),
            Config(),
        )

    def test_missing_keys_give_defaults(self):
        self.assertEqual(
            parse_config(b"features: [dind]\n"), Config(features=frozenset({Feature.DIND}))
        )

    def test_parses_every_key(self):
        config = parse_config(
            b"user: dev\n"
            b"env:\n"
            b"  DATABASE_URL: 'postgres://localhost/db'\n"
            b"  NGINX_TOKEN: {from: proxy_token}\n"
            b"  TEMPLATE_LOOKALIKE: '{from: proxy_token}'\n"
            b"extensions:\n  - rust-lang.rust-analyzer\n  - anthropic.claude-code@2.1.0\n"
            b"features: [dind]\n"
            b"upstreams: [gitlab, rxkv]\n"
        )
        self.assertEqual(config.user, "dev")
        self.assertEqual(
            config.env,
            {
                "DATABASE_URL": "postgres://localhost/db",
                "NGINX_TOKEN": GeneratedSource.PROXY_TOKEN,
                "TEMPLATE_LOOKALIKE": "{from: proxy_token}",
            },
        )
        self.assertEqual(
            config.extensions, ("rust-lang.rust-analyzer", "anthropic.claude-code@2.1.0")
        )
        self.assertEqual(config.features, frozenset({Feature.DIND}))
        self.assertEqual(config.upstreams, ("gitlab", "rxkv"))

    def test_env_is_read_only(self):
        for config in (parse_config(b"env:\n  A: 'x'\n"), Config(env={"A": "x"})):
            with self.subTest(config), self.assertRaises(TypeError):
                config.env["A"] = "y"

    def test_env_is_copied(self):
        source = {"A": "x"}
        config = Config(env=source)
        source["A"] = "y"
        self.assertEqual(config.env["A"], "x")

    def test_errors_of_the_yaml_library_are_reported(self):
        # These inputs make safe_load raise errors of several types, and
        # each one must reach the person as a CommandError.
        depth = sys.getrecursionlimit() * 3
        cases = {
            "python tag": b"env: !!python/object/apply:os.system ['id']\n",
            "unhashable key": b"? [a]\n: 1\n",
            "int tag": b"user: !!int x\n",
            "bool tag": b"user: !!bool x\n",
            "timestamp tag": b"env:\n  A: !!timestamp x\n",
            "invalid date": b"user: 2020-99-99\n",
            "long integer": b"user: " + b"9" * (sys.get_int_max_str_digits() + 1) + b"\n",
            "deep nesting": b"extensions: " + b"[" * depth + b"]" * depth + b"\n",
        }
        for label, data in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, "not valid YAML"):
                parse_config(data)

    def test_rejects_invalid_configs(self):
        # Each case names text that this project writes for the rule of that
        # case, so a case cannot pass by failing elsewhere.
        cases = {
            "unknown key": (b"mounts: [/]\n", "unknown keys: 'mounts'"),
            "old dind key": (b"dind: true\n", "unknown keys: 'dind'"),
            "control character in unknown key": (b'"\\e[2Kx": 1\n', r"unknown keys: '\\x1b\[2Kx'"),
            "not a mapping": (b"- a\n", "must be a mapping"),
            "not utf-8": (b"user: \xff\n", "not UTF-8"),
            "user with slash": (b"user: ../root\n", "user must be"),
            "user with trailing newline": (b'user: "dev\\n"\n', "user must be"),
            "env not a mapping": (b"env: [A]\n", "env must be a mapping"),
            "env name null": (b"env:\n  ~: 'x'\n", "name of type NoneType"),
            "env name starting with a digit": (b"env:\n  1A: 'x'\n", "invalid name: '1A'"),
            "env name with space": (b"env:\n  'A B': 'x'\n", "invalid name"),
            "env name with trailing newline": (b'env:\n  "A\\n": "x"\n', "invalid name"),
            "env value null": (b"env:\n  A:\n", "env A must be a quoted string"),
            "env value list": (b"env:\n  A: [x]\n", "env A must be a quoted string"),
            "unquoted number": (b"env:\n  PORT: 5432\n", "env PORT must be a quoted string"),
            "unquoted boolean": (b"env:\n  FLAG: yes\n", "env FLAG must be a quoted string"),
            "set tag": (b"env:\n  A: !!set {a}\n", "env A must be a quoted string"),
            "newline in value": (b'env:\n  A: "x\\ny"\n', "NUL or a newline"),
            "NUL in value": (b'env:\n  A: "x\\0y"\n', "NUL or a newline"),
            "unknown source": (
                b"env:\n  A: {from: host_env}\nupstreams: [gitlab]\n",
                "'from' of env A must be one of: proxy_token",
            ),
            "source not a string": (b"env:\n  A: {from: [x]}\n", "'from' of env A must be one of"),
            "extra key in source": (
                b"env:\n  A: {from: proxy_token, name: HOME}\n",
                "only 'from'",
            ),
            "proxy token without upstreams": (
                b"env:\n  A: {from: proxy_token}\n",
                "upstreams is empty",
            ),
            "extensions not a list": (b"extensions: a.b\n", "extensions must be a list"),
            "extension null": (b"extensions: [~]\n", "item of type NoneType"),
            "extension list": (b"extensions: [[a.b]]\n", "item of type list"),
            "extension with shell": (
                b"extensions:\n  - 'a.b; rm x'\n",
                r"invalid item: 'a.b; rm x'. An item must have the form publisher.name\[@version\]",
            ),
            "extension with trailing newline": (b'extensions:\n  - "a.b\\n"\n', "invalid item"),
            "extension twice": (b"extensions: [a.b, a.b]\n", "twice"),
            "features not a list": (b"features: dind\n", "features must be a list"),
            "unknown feature": (b"features: [gpu]\n", "feature 'gpu' must be one of: dind"),
            "feature in capitals": (b"features: [DIND]\n", "feature 'DIND' must be one of: dind"),
            "feature twice": (b"features: [dind, dind]\n", "twice"),
            "upstream with dot": (b"upstreams: [gitlab.com]\n", "invalid item"),
            "upstream ending with a hyphen": (
                b"upstreams: [gitlab-]\n",
                "invalid item: 'gitlab-'. An item must have 1 to 63 .* must not start or end",
            ),
            "upstream twice": (b"upstreams: [gitlab, gitlab]\n", "twice"),
        }
        for label, (data, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                parse_config(data)

    def test_aliased_item_is_not_expanded_in_the_message(self):
        # Each level doubles the size of the repr, so 40 levels would be
        # about 2**40 items if the message expanded the item.
        levels = ["&l0 [x, x]"] + [
            f"&l{level} [*l{level - 1}, *l{level - 1}]" for level in range(1, 40)
        ]
        data = ("extensions:\n  - [" + ", ".join(levels) + "]\n").encode()
        with self.assertRaisesRegex(CommandError, "item of type list"):
            parse_config(data)


if __name__ == "__main__":
    unittest.main()
