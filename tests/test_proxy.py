import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from normalbox.errors import CommandError
from normalbox.proxy import SCRIPT_SOURCE, build_config
from normalbox.trust import Upstream, UpstreamType


class ProxyConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()

    def upstream(self, *, name="gitlab", url="https://gitlab.example.com", secret="glpat-abc"):
        path = self.base / f"{name}-secret"
        path.write_text(f"{secret}\n")
        os.chmod(path, 0o600)
        return Upstream(name=name, type=UpstreamType.BEARER, url=url, secret_path=path)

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
            proxy_token="ab12",
        )
        self.assertIn("js_set $normalbox_authorization bearer.authorization;", text)
        for name, url in (
            ("gitlab", "https://gitlab.example.com"),
            ("rxkv", "https://rxkv.example.com:8443"),
        ):
            with self.subTest(name):
                server = self.server_of(text=text, name=name)
                self.assertIn(f"set $normalbox_upstream {name};", server)
                self.assertIn(f"set $normalbox_secret_file /run/secrets/{name};", server)
                self.assertIn(f"proxy_pass {url};", server)
                self.assertIn("proxy_set_header Authorization $normalbox_authorization;", server)
        self.assertNotIn("glpat-abc", text)
        self.assertNotIn("r/x+=", text)

    def test_server_block_in_full(self):
        # The order matters, because the guard reads the variable that the
        # script computes from the variables set before it.
        server = self.server_of(
            text=build_config(upstreams=[self.upstream()], proxy_token="ab12"), name="gitlab"
        )
        self.assertEqual(
            server,
            "server {\n"
            "    listen 80;\n"
            "    server_name gitlab;\n"
            "\n"
            '    if ($http_authorization != "Bearer ab12") {\n'
            '        return 401 "Unauthorized\\n";\n'
            "    }\n"
            "\n"
            "    location / {\n"
            "        set $normalbox_upstream gitlab;\n"
            "        set $normalbox_secret_file /run/secrets/gitlab;\n"
            '        if ($normalbox_authorization = "") {\n'
            '            return 502 "the proxy cannot read the secret of gitlab\\n";\n'
            "        }\n"
            "        proxy_pass https://gitlab.example.com;\n"
            "        proxy_set_header Authorization $normalbox_authorization;\n"
            "        proxy_ssl_server_name on;\n"
            "        proxy_ssl_verify on;\n"
            "        proxy_ssl_verify_depth 3;\n"
            "        proxy_ssl_trusted_certificate /etc/ssl/certs/ca-certificates.crt;\n"
            "    }\n"
            "}\n",
        )

    def test_requires_the_proxy_token(self):
        server = self.server_of(
            text=build_config(upstreams=[self.upstream()], proxy_token="ab12"), name="gitlab"
        )
        self.assertIn('if ($http_authorization != "Bearer ab12") {\n        return 401', server)

    def test_checks_the_certificate_of_the_upstream(self):
        server = self.server_of(
            text=build_config(upstreams=[self.upstream()], proxy_token="ab12"), name="gitlab"
        )
        self.assertIn("proxy_ssl_verify on;", server)
        self.assertIn("proxy_ssl_server_name on;", server)

    def test_rejects_other_host_names(self):
        self.assertIn(
            'listen 80 default_server;\n    return 404 "Not Found\\n";',
            build_config(upstreams=[self.upstream()], proxy_token="ab12"),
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
                build_config(upstreams=[self.upstream(url=url)], proxy_token="ab12")

    def test_accepts_a_port_in_range(self):
        build_config(
            upstreams=[self.upstream(url="https://gitlab.example.com:65535")], proxy_token="ab12"
        )

    def test_answers_an_error_when_the_script_gives_no_secret(self):
        server = self.server_of(
            text=build_config(upstreams=[self.upstream()], proxy_token="ab12"), name="gitlab"
        )
        self.assertIn(
            'if ($normalbox_authorization = "") {\n'
            '            return 502 "the proxy cannot read the secret of gitlab\\n";',
            server,
        )

    def test_rejects_a_secret_that_is_not_a_bearer_credential(self):
        for secret in ('a"b', "a b", "a$b", "a;b", "a\\b", "=a", "a=b"):
            with (
                self.subTest(secret),
                self.assertRaisesRegex(CommandError, "must hold a secret that has the form"),
            ):
                build_config(upstreams=[self.upstream(secret=secret)], proxy_token="ab12")


def accepted_at_start(upstream):
    try:
        build_config(upstreams=[upstream], proxy_token="ab12")
    except CommandError:
        return False
    return True


# bearer.js runs in njs in the proxy. node runs the same module for the tests.
_SCRIPT_RUNNER = """
import bearer from %s;
const request = {variables: %s};
try {
    console.log(JSON.stringify({value: bearer.authorization(request)}));
} catch (error) {
    console.log(JSON.stringify({error: error.message, code: error.code}));
}
"""


class BearerScriptTest(unittest.TestCase):
    def setUp(self):
        # The tests fail without node, because bearer.js guards the secret at
        # each request and nothing else runs it.
        if shutil.which("node") is None:
            self.fail("node is required to test proxy/bearer.js")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.secret_file = Path(self.tmp.name) / "gitlab"

    def authorize(self):
        variables = {"normalbox_upstream": "gitlab", "normalbox_secret_file": str(self.secret_file)}
        runner = _SCRIPT_RUNNER % (
            json.dumps(SCRIPT_SOURCE.as_uri()),
            json.dumps(variables),
        )
        result = subprocess.run(
            ["node", "--input-type=module", "-e", runner],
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

    def test_throws_for_a_missing_file(self):
        self.assertEqual(self.authorize()["code"], "ENOENT")

    def test_accepts_the_same_secrets_as_the_check_at_the_start(self):
        # The proxy and the host tools check the form of a secret separately,
        # so both must accept and reject the same secrets.
        upstream = Upstream(
            name="gitlab",
            type=UpstreamType.BEARER,
            url="https://gitlab.example.com",
            secret_path=self.secret_file,
        )
        os.chmod(self.secret_file.parent, 0o700)
        for secret in ("glpat-abc", "r/x+=", "a.b_c~d", "abc==", 'a"b', "a b", "=a", "a=b", "a$b"):
            with self.subTest(secret):
                self.secret_file.write_text(f"{secret}\n")
                os.chmod(self.secret_file, 0o600)
                self.assertEqual("value" in self.authorize(), accepted_at_start(upstream))


if __name__ == "__main__":
    unittest.main()
