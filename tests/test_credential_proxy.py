import json
import os
import re
import shutil
import tempfile
import unittest
import uuid
from dataclasses import dataclass
from pathlib import Path

from normalbox import credential_proxy
from normalbox.credential_proxy import (
    SCRIPT_SOURCE,
    ProxyHostSet,
    ProxyTokenSet,
    build_config,
    proxy_hosts,
)
from normalbox.credential_proxy.certificates import issue_certificates
from normalbox.errors import CommandError
from normalbox.host_name import HostName
from normalbox.nginx_release import NGINX_IMAGE
from normalbox.trust import (
    BearerType,
    CustomType,
    Upstream,
    UpstreamAccess,
    UpstreamUrl,
)
from tests import TESTS_ROOT
from tests.docker_fixtures import run_docker

_BEARER_TYPE = BearerType()
_PROXY_TOKENS = ProxyTokenSet(workspace="ab12", upstreams={})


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
        access=UpstreamAccess.NAME,
    ):
        path = self.base / f"{name}-secret"
        path.write_text(f"{secret}\n")
        os.chmod(path, 0o600)
        return Upstream(
            name=name,
            type=upstream_type,
            url=UpstreamUrl.parse(url),
            secret_path=path,
            read_only=read_only,
            access=access,
        )

    def intercepted(self, name, *, url="https://api.stripe.com", upstream_type=_BEARER_TYPE):
        return self.upstream(
            name=name,
            url=url,
            secret=f"sk_{name}",
            upstream_type=upstream_type,
            access=UpstreamAccess.INTERCEPT,
        )

    def backlog(self, *, header="Backlog-API-Key", secret="k3y!", read_only=False):
        return self.upstream(
            name="backlog",
            url="https://example.backlog.com",
            secret=secret,
            upstream_type=CustomType(header),
            read_only=read_only,
        )

    def server_of(self, *, text, name, listen="80"):
        match = re.search(
            rf"server {{\n    listen {listen};\n    server_name {name};\n.*?\n}}\n", text, re.S
        )
        self.assertIsNotNone(match, text)
        return match[0]

    def selections(self, server):
        """Returns the tokens of the server and the names of the upstreams that they select."""
        return re.findall(
            r'if \(\$http_authorization = "Bearer (\w+)"\) \{\n'
            r" *set \$normalbox_selected ([\w-]+);",
            server,
        )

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
        proxy_tokens = ProxyTokenSet(workspace="ab12", upstreams={"gitlab": "cd34"})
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
            proxy_tokens=ProxyTokenSet(workspace="ab12", upstreams={"gitlab": "cd34"}),
        )
        cases = (
            ("gitlab", [("ab12", "gitlab"), ("cd34", "gitlab")]),
            ("backlog", [("ab12", "backlog")]),
        )
        for name, selections in cases:
            with self.subTest(name):
                server = self.server_of(text=text, name=name)
                self.assertEqual(self.selections(server), selections)
                self.assertIn(
                    'if ($normalbox_selected = "") {\n        return 401 "Unauthorized\\n";',
                    server,
                )

    def test_intercept_server_block_in_full(self):
        proxy_tokens = ProxyTokenSet(workspace="ab12", upstreams={"stripe-test": "cd34"})
        server = self.server_of(
            text=build_config(
                upstreams=[self.intercepted("stripe-test")], proxy_tokens=proxy_tokens
            ),
            name="api.stripe.com",
            listen="443 ssl",
        )
        self.assertEqual(
            server,
            (TESTS_ROOT / "credential_proxy" / "stripe-server-block.conf").read_text(),
        )

    def test_upstreams_that_share_a_host_accept_only_their_own_tokens(self):
        upstreams = [
            self.intercepted("stripe-development"),
            self.intercepted("stripe-test", upstream_type=CustomType("X-Key")),
            self.intercepted("stripe-other"),
        ]
        proxy_tokens = ProxyTokenSet(
            workspace="ab12",
            upstreams={"stripe-development": "cd34", "stripe-test": "ef56", "stripe-other": "ab78"},
        )
        text = build_config(upstreams=upstreams, proxy_tokens=proxy_tokens)
        server = self.server_of(text=text, name="api.stripe.com", listen="443 ssl")
        self.assertEqual(
            self.selections(server),
            [("cd34", "stripe-development"), ("ef56", "stripe-test"), ("ab78", "stripe-other")],
        )
        self.assertEqual(text.count("server_name api.stripe.com;"), 1)
        for upstream in upstreams:
            with self.subTest(upstream.name):
                self.assertIn(f"    location @{upstream.name} {{\n", server)
        self.assertIn("proxy_set_header X-Key $normalbox_credential;", server)

    def test_an_intercepted_host_gets_a_server_for_each_port(self):
        text = build_config(
            upstreams=[
                self.intercepted("stripe-test"),
                self.intercepted("stripe-files", url="https://api.stripe.com:8443"),
            ],
            proxy_tokens=_PROXY_TOKENS,
        )
        for listen, name in (("443 ssl", "stripe-test"), ("8443 ssl", "stripe-files")):
            with self.subTest(listen):
                server = self.server_of(text=text, name="api.stripe.com", listen=listen)
                self.assertEqual(self.selections(server), [("ab12", name)])
        for port in (443, 8443):
            self.assertIn(
                f"    listen {port} ssl default_server;\n    ssl_reject_handshake on;\n"
                '    return 404 "Not Found\\n";\n',
                text,
            )

    def test_a_config_without_intercept_listens_only_on_the_port_80(self):
        text = build_config(upstreams=[self.upstream()], proxy_tokens=_PROXY_TOKENS)
        self.assertEqual(re.findall(r"listen (\d+)", text), ["80", "80"])

    def test_returns_the_host_names_of_the_upstreams(self):
        upstreams = [
            self.intercepted("stripe-test"),
            self.upstream(),
            self.intercepted("stripe-files", url="https://api.stripe.com:8443"),
            self.intercepted("github", url="https://api.github.com"),
        ]
        hosts = proxy_hosts(upstreams)
        self.assertEqual(
            hosts,
            ProxyHostSet(
                upstream_names=("gitlab",),
                intercepted_hosts=(HostName("api.stripe.com"), HostName("api.github.com")),
            ),
        )
        self.assertEqual(hosts.aliases(), ["gitlab", "api.stripe.com", "api.github.com"])

    def test_rejects_hosts_that_would_resolve_to_the_proxy(self):
        cases = {
            "name upstream to an intercepted host": (
                [self.intercepted("stripe-test"), self.upstream(url="https://api.stripe.com")],
                "^upstream gitlab has access name and the host api.stripe.com,"
                " which another upstream of the run intercepts$",
            ),
            "intercepted host that is the name of an upstream": (
                [self.upstream(name="internal"), self.intercepted("x", url="https://internal")],
                "^upstream x intercepts the host internal, which is the name of another"
                " upstream of the run$",
            ),
            "port 80": (
                [self.intercepted("stripe-test", url="https://api.stripe.com:80")],
                "^upstream stripe-test has access intercept, so its url must not have the port 80",
            ),
        }
        for label, (upstreams, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(CommandError, message):
                build_config(upstreams=upstreams, proxy_tokens=_PROXY_TOKENS)

    def test_rejects_an_upstream_that_shares_its_host_without_its_own_token(self):
        with self.assertRaisesRegex(
            CommandError,
            "^upstream stripe-test shares the host api.stripe.com and the port 443 with another"
            " upstream, so env of config.yaml must give its token with"
            " 'from: {proxy_token: stripe-test}'$",
        ):
            build_config(
                upstreams=[self.intercepted("stripe-development"), self.intercepted("stripe-test")],
                proxy_tokens=ProxyTokenSet(
                    workspace="ab12", upstreams={"stripe-development": "cd34"}
                ),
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


_PYTHON_IMAGE = "python:3-alpine"
_INTERCEPTED_HOST = "api.example.com"
# A public host that answers a GET without a valid secret.
_RELAYED_HOST = "example.com"


def _build_request(*, host, token, method="POST"):
    return (
        f"{method} / HTTP/1.1\r\nHost: {host}\r\nAuthorization: Bearer {token}\r\n"
        "Content-Length: 0\r\nConnection: close\r\n\r\n"
    )


def _make_intercepted_upstream(secret_dir, *, name, upstream_type, url, secret, read_only=False):
    """Returns an upstream with access intercept, whose secret is in a new file in `secret_dir`."""
    path = secret_dir / name
    path.write_text(f"{secret}\n")
    os.chmod(path, 0o600)
    return Upstream(
        name=name,
        type=upstream_type,
        url=UpstreamUrl.parse(url),
        secret_path=path,
        read_only=read_only,
        access=UpstreamAccess.INTERCEPT,
    )


@dataclass(frozen=True)
class _ProxyNetwork:
    """The Docker network of a proxy, and the file of the CA that a client in the network trusts."""

    name: str
    ca_file: Path


def _start_proxy_in_new_network(test_case, *, base, upstreams, proxy_tokens):
    """Starts the proxy of `upstreams` in a new network, and returns the network.

    The files of the proxy are written under `base`.
    """
    config = build_config(upstreams=upstreams, proxy_tokens=proxy_tokens)
    hosts = proxy_hosts(upstreams)
    certificates = issue_certificates(hosts=hosts.intercepted_hosts)
    # The directory is copied to SECRET_DIR_TARGET, so the copy of each secret
    # has the name of the file that secret_target gives.
    secret_copies = base / "proxy-secrets"
    secret_copies.mkdir()
    for upstream in upstreams:
        secret_copy = secret_copies / Path(credential_proxy.secret_target(upstream)).name
        shutil.copy(upstream.secret_path, secret_copy)
        # nginx of the image reads the files as another user than the owner.
        os.chmod(secret_copy, 0o644)
    (base / "default.conf").write_text(config)
    ca_file = base / "ca.crt"
    ca_file.write_text(certificates.ca_certificate)
    tls = base / "tls"
    tls.mkdir()
    for host, certificate_and_key in certificates.sites.items():
        (tls / credential_proxy.certificate_file_name(host)).write_text(
            certificate_and_key.certificate
        )
        (tls / credential_proxy.key_file_name(host)).write_text(certificate_and_key.key)
        os.chmod(tls / credential_proxy.key_file_name(host), 0o644)
    script = base / "njs"
    script.mkdir()
    shutil.copy(SCRIPT_SOURCE, script / Path(credential_proxy.SCRIPT_TARGET).name)

    network = f"normalbox-test-{uuid.uuid4().hex[:12]}"
    run_docker("network", "create", network)
    test_case.addCleanup(run_docker, "network", "rm", network, check=False)
    aliases = [option for alias in hosts.aliases() for option in ("--network-alias", alias)]
    proxy_container = run_docker(
        *("create", "--network", network, *aliases),
        *(NGINX_IMAGE, *credential_proxy.COMMAND),
    ).stdout.strip()
    test_case.addCleanup(run_docker, "rm", "-f", proxy_container, check=False)
    # The files are copied, because the daemon can be on another file
    # system than the test.
    for source, container_path in (
        (base / "default.conf", credential_proxy.CONFIG_TARGET),
        (script, str(Path(credential_proxy.SCRIPT_TARGET).parent)),
        (secret_copies, credential_proxy.SECRET_DIR_TARGET),
        (tls, credential_proxy.TLS_DIR_TARGET),
    ):
        run_docker("cp", str(source), f"{proxy_container}:{container_path}")
    run_docker("start", proxy_container)
    return _ProxyNetwork(name=network, ca_file=ca_file)


def _path_in_container(path):
    """Returns the path in a container for the file `path` of the host."""
    return f"/{path.name}"


def _run_client(test_case, *, network, script, arguments, files, requests):
    """Runs `script` of `tests/credential_proxy` in `network`, and returns its JSON output.

    The client reads `requests` as JSON on its standard input. Each file of
    `files` is copied to the path that `_path_in_container` gives.
    """
    client_container = run_docker(
        *("create", "-i", "--network", network, _PYTHON_IMAGE),
        *("python", _path_in_container(Path(script)), *arguments),
    ).stdout.strip()
    test_case.addCleanup(run_docker, "rm", "-f", client_container, check=False)
    for path in (TESTS_ROOT / "credential_proxy" / script, *files):
        run_docker("cp", str(path), f"{client_container}:{_path_in_container(path)}")
    result = run_docker("start", "-a", "-i", client_container, input_text=json.dumps(requests))
    return json.loads(result.stdout)


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run containers with Docker and the network",
)
class InterceptServerTest(unittest.TestCase):
    """Starts nginx with 2 upstreams that share an intercepted host, and 1 that it relays.

    The 2 upstreams that share a host are read-only, so the location of each
    answers POST itself. The relayed upstream is the public host
    `_RELAYED_HOST`, so its test needs a connection to the Internet.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        secret_dir = base / "secrets"
        secret_dir.mkdir()
        upstreams = [
            _make_intercepted_upstream(
                secret_dir,
                name=name,
                upstream_type=_BEARER_TYPE,
                url=f"https://{host}",
                secret=f"secret-of-{name}",
                read_only=read_only,
            )
            for name, host, read_only in (
                ("first", _INTERCEPTED_HOST, True),
                ("second", _INTERCEPTED_HOST, True),
                ("relayed", _RELAYED_HOST, False),
            )
        ]
        self.proxy_network = _start_proxy_in_new_network(
            self,
            base=base,
            upstreams=upstreams,
            proxy_tokens=ProxyTokenSet(
                workspace="ws00", upstreams={"first": "1a", "second": "2b", "relayed": "3c"}
            ),
        )

    def ask(self, *requests):
        """Returns the answer of the proxy to each pair of a name for SNI and a request."""
        return _run_client(
            self,
            network=self.proxy_network.name,
            script="intercept_client.py",
            arguments=[_INTERCEPTED_HOST, _path_in_container(self.proxy_network.ca_file)],
            files=[self.proxy_network.ca_file],
            requests=requests,
        )

    def test_selects_the_upstream_by_its_token(self):
        first, second = self.ask(
            (_INTERCEPTED_HOST, _build_request(host=_INTERCEPTED_HOST, token="1a")),
            (_INTERCEPTED_HOST, _build_request(host=_INTERCEPTED_HOST, token="2b")),
        )
        self.assertTrue(first.startswith("HTTP/1.1 405 "), first)
        self.assertTrue(first.endswith("upstream first is read-only\n"), first)
        self.assertTrue(second.endswith("upstream second is read-only\n"), second)

    def test_relays_a_request_to_the_upstream_over_verified_tls(self):
        # The proxy resolves the host with its resolver, sends the host in
        # SNI and verifies the certificate of the upstream.
        (answer,) = self.ask(
            (_RELAYED_HOST, _build_request(host=_RELAYED_HOST, token="3c", method="GET"))
        )
        self.assertTrue(answer.startswith("HTTP/1.1 200 "), answer)
        self.assertIn("Example Domain", answer)

    def test_rejects_the_workspace_token_on_a_shared_host(self):
        (answer,) = self.ask(
            (_INTERCEPTED_HOST, _build_request(host=_INTERCEPTED_HOST, token="ws00"))
        )
        self.assertTrue(answer.startswith("HTTP/1.1 401 "), answer)

    def test_rejects_the_handshake_for_another_host(self):
        self.assertEqual(
            self.ask(("other.example", _build_request(host="other.example", token="1a"))),
            [None],
        )

    def test_answers_404_to_a_request_for_another_host(self):
        (answer,) = self.ask((_INTERCEPTED_HOST, _build_request(host="other.example", token="1a")))
        self.assertTrue(answer.startswith("HTTP/1.1 404 "), answer)
        self.assertTrue(answer.endswith("\r\n\r\nNot Found\n"), answer)


def accepted_at_start(upstream):
    try:
        build_config(upstreams=[upstream], proxy_tokens=_PROXY_TOKENS)
    except CommandError:
        return False
    return True


_SCRIPT_RUNNER = TESTS_ROOT / "credential_proxy" / "credential-runner.js"
_SCRIPT_DIR_IN_CONTAINER = "/njs"


def _header_value_call(*, type_name, secret=None):
    """Returns a call of header_value for `credential-runner.js`."""
    call = {"variables": {"normalbox_upstream": "gitlab", "normalbox_upstream_type": type_name}}
    if secret is not None:
        call["secret"] = secret
    return call


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to run njs of the image of nginx with Docker",
)
class CredentialScriptTest(unittest.TestCase):
    """Runs the script of the proxy in njs of the image that the proxy runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_calls(self, *calls):
        """Returns the result of each call of `credential-runner.js`."""
        calls_file = Path(self.tmp.name) / "calls.json"
        calls_file.write_text(json.dumps(calls))
        container = run_docker(
            *("create", NGINX_IMAGE),
            *("njs", "-p", _SCRIPT_DIR_IN_CONTAINER, _path_in_container(_SCRIPT_RUNNER)),
        ).stdout.strip()
        self.addCleanup(run_docker, "rm", "-f", container, check=False)
        script_dir = Path(self.tmp.name) / "njs"
        script_dir.mkdir()
        shutil.copy(SCRIPT_SOURCE, script_dir / SCRIPT_SOURCE.name)
        run_docker("cp", str(script_dir), f"{container}:{_SCRIPT_DIR_IN_CONTAINER}")
        for path in (_SCRIPT_RUNNER, calls_file):
            run_docker("cp", str(path), f"{container}:{_path_in_container(path)}")
        result = run_docker("start", "-a", container)
        return json.loads(result.stdout)

    def test_gives_the_secret_without_the_newline_at_the_end(self):
        contents = ("glpat-abc\n", "glpat-abc")
        results = self.run_calls(
            *(_header_value_call(type_name="bearer", secret=content) for content in contents)
        )
        self.assertEqual(results, [{"value": "Bearer glpat-abc"}] * len(contents))

    def test_throws_for_a_secret_that_upstream_read_secret_rejects(self):
        contents = ("glpat-abc\n\n", "a\nb\n", "a b\n", "")
        results = self.run_calls(
            *(_header_value_call(type_name="bearer", secret=content) for content in contents)
        )
        for content, result in zip(contents, results, strict=True):
            with self.subTest(content):
                self.assertIn("is not a Bearer credential", result["error"])

    def test_gives_a_custom_secret_as_it_is(self):
        self.assertEqual(
            self.run_calls(_header_value_call(type_name="custom", secret="k3y!\n")),
            [{"value": "k3y!"}],
        )

    def test_throws_for_an_unknown_type(self):
        (result,) = self.run_calls(_header_value_call(type_name="basic", secret="glpat-abc\n"))
        self.assertIn("unknown type", result["error"])

    def test_throws_for_a_missing_file(self):
        (result,) = self.run_calls(_header_value_call(type_name="bearer"))
        self.assertEqual(result["code"], "ENOENT")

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
            "glpat-abc\n",
        )
        custom_secrets = ("k3y!", "~", 'a"b', "a b", "a\tb", "a\x7fb", "\u00e9", "k3y!\n")
        cases = [
            (upstream_type, f"{secret}\n")
            for upstream_type, secrets in (
                (BearerType(), bearer_secrets),
                (CustomType("Backlog-API-Key"), custom_secrets),
            )
            for secret in secrets
        ]
        results = self.run_calls(
            *(
                _header_value_call(type_name=upstream_type.type_name, secret=content)
                for upstream_type, content in cases
            )
        )
        secret_file = Path(self.tmp.name) / "gitlab"
        os.chmod(secret_file.parent, 0o700)
        for (upstream_type, content), result in zip(cases, results, strict=True):
            with self.subTest(type=upstream_type.type_name, content=content):
                secret_file.write_text(content)
                os.chmod(secret_file, 0o600)
                upstream = Upstream(
                    name="gitlab",
                    type=upstream_type,
                    url=UpstreamUrl.parse("https://gitlab.example.com"),
                    secret_path=secret_file,
                )
                self.assertEqual("value" in result, accepted_at_start(upstream))


if __name__ == "__main__":
    unittest.main()
