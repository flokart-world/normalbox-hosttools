import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from normalbox.credential_proxy import SCRIPT_SOURCE, ProxyTokens, build_config
from normalbox.errors import CommandError
from normalbox.trust import BearerType, CustomType, Upstream
from tests import TESTS_ROOT

_BEARER_TYPE = BearerType()
_PROXY_TOKENS = ProxyTokens(workspace="ab12", upstreams={})


class ProxyConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()

    def upstream(
        self,
        *,
        name="gitlab",
        url="https://gitlab.example.com",
        secret="glpat-abc",
        upstream_type=_BEARER_TYPE,
        read_only=False,
    ):
        path = self.base / f"{name}-secret"
        path.write_text(f"{secret}\n")
        os.chmod(path, 0o600)
        return Upstream(
            name=name, type=upstream_type, url=url, secret_path=path, read_only=read_only
        )

    def backlog(self, *, header="Backlog-API-Key", secret="k3y!", read_only=False):
        return self.upstream(
            name="backlog",
            url="https://example.backlog.com",
            secret=secret,
            upstream_type=CustomType(header),
            read_only=read_only,
        )

    def server_of(self, *, text, name):
        match = re.search(
            rf"server {{\n    listen 80;\n    server_name {name};\n.*?\n}}\n", text, re.S
        )
        self.assertIsNotNone(match, text)
        return match[0]

    def test_relays_each_upstream_with_the_secret_from_its_file(self):
        text = build_config(
            upstreams=[
                self.upstream(),
                self.upstream(name="rxkv", url="https://rxkv.example.com:8443", secret="r/x+="),
            ],
            proxy_tokens=_PROXY_TOKENS,
        )
        self.assertIn("js_set $normalbox_credential credential.header_value;", text)
        for name, url in (
            ("gitlab", "https://gitlab.example.com"),
            ("rxkv", "https://rxkv.example.com:8443"),
        ):
            with self.subTest(name):
                server = self.server_of(text=text, name=name)
                self.assertIn(f"set $normalbox_upstream {name};", server)
                self.assertIn(f"set $normalbox_secret_file /run/secrets/{name};", server)
                self.assertIn(f"proxy_pass {url};", server)
                self.assertIn("proxy_set_header Authorization $normalbox_credential;", server)
        self.assertNotIn("glpat-abc", text)
        self.assertNotIn("r/x+=", text)

    def test_server_block_in_full(self):
        # The order matters, because the guard reads the variable that the
        # script computes from the variables set before it.
        proxy_tokens = ProxyTokens(workspace="ab12", upstreams={"gitlab": "cd34"})
        server = self.server_of(
            text=build_config(upstreams=[self.upstream()], proxy_tokens=proxy_tokens),
            name="gitlab",
        )
        self.assertEqual(
            server,
            (TESTS_ROOT / "credential_proxy" / "gitlab-server-block.conf").read_text(),
        )

    def test_custom_server_block_in_full(self):
        server = self.server_of(
            text=build_config(upstreams=[self.backlog(read_only=True)], proxy_tokens=_PROXY_TOKENS),
            name="backlog",
        )
        self.assertEqual(
            server,
            (TESTS_ROOT / "credential_proxy" / "backlog-server-block.conf").read_text(),
        )

    def test_custom_header_authorization_replaces_the_proxy_token(self):
        for header in ("Authorization", "authorization"):
            with self.subTest(header):
                server = self.server_of(
                    text=build_config(
                        upstreams=[self.backlog(header=header)], proxy_tokens=_PROXY_TOKENS
                    ),
                    name="backlog",
                )
                self.assertNotIn('proxy_set_header Authorization "";', server)
                self.assertIn(f"proxy_set_header {header} $normalbox_credential;", server)

    def test_relays_each_method_unless_read_only(self):
        for upstream in (self.upstream(), self.backlog()):
            with self.subTest(upstream.name):
                server = self.server_of(
                    text=build_config(upstreams=[upstream], proxy_tokens=_PROXY_TOKENS),
                    name=upstream.name,
                )
                self.assertNotIn("$request_method", server)

    def test_accepts_only_the_proxy_tokens_of_the_upstream(self):
        text = build_config(
            upstreams=[self.upstream(), self.backlog()],
            proxy_tokens=ProxyTokens(workspace="ab12", upstreams={"gitlab": "cd34"}),
        )
        cases = (("gitlab", ["ab12", "cd34"]), ("backlog", ["ab12"]))
        for name, accepted in cases:
            with self.subTest(name):
                server = self.server_of(text=text, name=name)
                self.assertEqual(
                    re.findall(r'if \(\$http_authorization = "Bearer (\w+)"\)', server), accepted
                )
                self.assertIn(
                    'if ($normalbox_authorized = "") {\n        return 401 "Unauthorized\\n";',
                    server,
                )

    def test_checks_the_certificate_of_the_upstream(self):
        server = self.server_of(
            text=build_config(upstreams=[self.upstream()], proxy_tokens=_PROXY_TOKENS),
            name="gitlab",
        )
        self.assertIn("proxy_ssl_verify on;", server)
        self.assertIn("proxy_ssl_server_name on;", server)

    def test_rejects_other_host_names(self):
        self.assertIn(
            'listen 80 default_server;\n    return 404 "Not Found\\n";',
            build_config(upstreams=[self.upstream()], proxy_tokens=_PROXY_TOKENS),
        )

    def test_rejects_a_url_that_is_not_https_host_and_port(self):
        for url in (
            "http://gitlab.example.com",
            "https://gitlab.example.com/",
            "https://gitlab.example.com/api",
            "https://GitLab.example.com",
            "https://gitlab.example.com:0",
            "https://gitlab.example.com:65536",
            "https://user@gitlab.example.com",
            "https://gitlab.example.com;",
            "https://gitlab.example.com\n",
        ):
            with (
                self.subTest(url),
                self.assertRaisesRegex(CommandError, "url of upstream gitlab .* must have"),
            ):
                build_config(upstreams=[self.upstream(url=url)], proxy_tokens=_PROXY_TOKENS)

    def test_accepts_a_port_in_range(self):
        build_config(
            upstreams=[self.upstream(url="https://gitlab.example.com:65535")],
            proxy_tokens=_PROXY_TOKENS,
        )

    def test_answers_an_error_when_the_script_gives_no_secret(self):
        server = self.server_of(
            text=build_config(upstreams=[self.upstream()], proxy_tokens=_PROXY_TOKENS),
            name="gitlab",
        )
        self.assertIn(
            'if ($normalbox_credential = "") {\n'
            '            return 502 "the proxy cannot read the secret of gitlab\\n";',
            server,
        )

    def test_rejects_a_secret_that_is_not_a_bearer_credential(self):
        for secret in ('a"b', "a b", "a$b", "a;b", "a\\b", "=a", "a=b"):
            with (
                self.subTest(secret),
                self.assertRaisesRegex(CommandError, "must hold a secret that has the form"),
            ):
                build_config(upstreams=[self.upstream(secret=secret)], proxy_tokens=_PROXY_TOKENS)

    def test_rejects_an_invalid_header_of_a_custom_upstream(self):
        for header in ("X Key", "X_Key", "X-Key:", "1-Key", "", "Host", "content-length"):
            with (
                self.subTest(header),
                self.assertRaisesRegex(
                    CommandError,
                    "header of upstream backlog in trust.yaml must be a header name of letters,"
                    " digits and '-'",
                ),
            ):
                build_config(upstreams=[self.backlog(header=header)], proxy_tokens=_PROXY_TOKENS)

    def test_rejects_a_custom_secret_with_a_character_that_is_not_visible_ascii(self):
        for secret in ("a b", "a\tb", "a\x7fb", "\u00e9"):
            with (
                self.subTest(secret),
                self.assertRaisesRegex(
                    CommandError, "must hold a secret that has only the visible characters"
                ),
            ):
                build_config(upstreams=[self.backlog(secret=secret)], proxy_tokens=_PROXY_TOKENS)


def accepted_at_start(upstream):
    try:
        build_config(upstreams=[upstream], proxy_tokens=_PROXY_TOKENS)
    except CommandError:
        return False
    return True


_SCRIPT_RUNNER = TESTS_ROOT / "credential_proxy" / "credential-runner.mjs"


class CredentialScriptTest(unittest.TestCase):
    def setUp(self):
        # The tests fail without node, because credential.js guards the secret
        # at each request and nothing else runs it.
        if shutil.which("node") is None:
            self.fail("node is required to test normalbox/credential_proxy/credential.js")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.secret_file = Path(self.tmp.name) / "gitlab"

    def authorize(self, upstream_type="bearer"):
        variables = {
            "normalbox_upstream": "gitlab",
            "normalbox_upstream_type": upstream_type,
            "normalbox_secret_file": str(self.secret_file),
        }
        result = subprocess.run(
            ["node", _SCRIPT_RUNNER],
            env={
                **os.environ,
                "SCRIPT_URL": SCRIPT_SOURCE.as_uri(),
                "VARIABLES": json.dumps(variables),
            },
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)

    def test_gives_the_secret_without_the_newline_at_the_end(self):
        for content in ("glpat-abc\n", "glpat-abc"):
            with self.subTest(content):
                self.secret_file.write_text(content)
                self.assertEqual(self.authorize(), {"value": "Bearer glpat-abc"})

    def test_throws_for_a_secret_that_upstream_read_secret_rejects(self):
        for content in ("glpat-abc\n\n", "a\nb\n", "a b\n", ""):
            with self.subTest(content):
                self.secret_file.write_text(content)
                self.assertIn("is not a Bearer credential", self.authorize()["error"])

    def test_gives_a_custom_secret_as_it_is(self):
        self.secret_file.write_text("k3y!\n")
        self.assertEqual(self.authorize("custom"), {"value": "k3y!"})

    def test_throws_for_an_unknown_type(self):
        self.secret_file.write_text("glpat-abc\n")
        self.assertIn("unknown type", self.authorize("basic")["error"])

    def test_throws_for_a_missing_file(self):
        self.assertEqual(self.authorize()["code"], "ENOENT")

    def test_accepts_the_same_secrets_as_the_check_at_the_start(self):
        # The proxy and the host tools check the form of a secret separately,
        # so both must accept and reject the same secrets.
        bearer_secrets = (
            "glpat-abc",
            "r/x+=",
            "a.b_c~d",
            "abc==",
            'a"b',
            "a b",
            "=a",
            "a=b",
            "a$b",
        )
        custom_secrets = ("k3y!", "~", 'a"b', "a b", "a\tb", "a\x7fb", "\u00e9")
        cases = (
            ("bearer", BearerType(), bearer_secrets),
            ("custom", CustomType("Backlog-API-Key"), custom_secrets),
        )
        os.chmod(self.secret_file.parent, 0o700)
        for type_name, upstream_type, secrets in cases:
            upstream = Upstream(
                name="gitlab",
                type=upstream_type,
                url="https://gitlab.example.com",
                secret_path=self.secret_file,
            )
            for secret in secrets:
                with self.subTest(type=type_name, secret=secret):
                    self.secret_file.write_text(f"{secret}\n")
                    os.chmod(self.secret_file, 0o600)
                    self.assertEqual(
                        "value" in self.authorize(type_name), accepted_at_start(upstream)
                    )


if __name__ == "__main__":
    unittest.main()
