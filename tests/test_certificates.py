import contextlib
import os
import shutil
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from normalbox.credential_proxy.certificates import issue_certificates
from normalbox.errors import CommandError
from normalbox.host_name import HostName


def verify_code_of_handshake(*, ca, certificate, key, server_hostname=None):
    """Returns the verify code if a TLS handshake fails, and None if it ends.

    The server presents `certificate`. The client trusts only `ca`. It
    checks the host name only when `server_hostname` is given.
    """
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certificate, key)
    client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_context.check_hostname = server_hostname is not None
    client_context.load_verify_locations(ca)
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(to_client, to_server, server_hostname=server_hostname)
    server = server_context.wrap_bio(to_server, to_client, server_side=True)
    # A TLS 1.3 handshake needs 2 flights from the client and 1 from the
    # server, so 3 rounds are enough.
    for _ in range(3):
        try:
            client.do_handshake()
            return None
        except ssl.SSLWantReadError:
            pass
        except ssl.SSLCertVerificationError as error:
            return error.verify_code
        with contextlib.suppress(ssl.SSLWantReadError):
            server.do_handshake()
    raise AssertionError("the handshake did not end")


def openssl(*args, cwd):
    return subprocess.run(["openssl", *args], cwd=cwd, capture_output=True, text=True, check=False)


class IssueCertificatesTest(unittest.TestCase):
    def setUp(self):
        # The tests fail without openssl, because the certificates must
        # pass the checks of a real client.
        if shutil.which("openssl") is None:
            self.fail("openssl is required to test normalbox/credential_proxy/certificates.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.certificates = issue_certificates(
            hosts=[HostName("api.example.com"), HostName("api.example.org")]
        )
        (self.base / "ca.crt").write_text(self.certificates.ca_certificate)

    def handshake(self, *, host, server_hostname):
        """Returns the verify code if a handshake fails, and None if it ends.

        The server presents the certificate of `host`.
        """
        certificate_and_key = self.certificates.sites[host]
        (self.base / "site.crt").write_text(certificate_and_key.certificate)
        (self.base / "site.key").write_text(certificate_and_key.key)
        return verify_code_of_handshake(
            ca=self.base / "ca.crt",
            certificate=self.base / "site.crt",
            key=self.base / "site.key",
            server_hostname=server_hostname,
        )

    def test_a_client_accepts_the_certificate_of_each_host(self):
        self.assertEqual(
            list(self.certificates.sites),
            [HostName("api.example.com"), HostName("api.example.org")],
        )
        for host in self.certificates.sites:
            with self.subTest(host):
                self.assertIsNone(self.handshake(host=host, server_hostname=str(host)))

    def test_a_client_rejects_a_certificate_for_another_host(self):
        # The code is X509_V_ERR_HOSTNAME_MISMATCH of OpenSSL.
        self.assertEqual(
            self.handshake(host=HostName("api.example.com"), server_hostname="api.example.org"), 62
        )

    def handshake_with_a_kept_ca(self, subject_alt_name):
        """Returns the verify code if a handshake fails, and None if it ends.

        The server presents a certificate of `subject_alt_name`, which a new
        CA signs.
        """
        directory = Path(tempfile.mkdtemp(dir=self.base))
        # The directory stays after the call, so that the test can sign a
        # certificate with the key of the CA.
        with mock.patch(
            "normalbox.credential_proxy.certificates.tempfile.TemporaryDirectory",
            return_value=contextlib.nullcontext(str(directory)),
        ):
            issue_certificates(hosts=[HostName("api.example.com")])
        (directory / "other.cnf").write_text(
            "[req]\nprompt = no\ndistinguished_name = dn\n[dn]\nCN = other\n"
            f"[ext]\nsubjectAltName = {subject_alt_name}\n"
        )
        signed = openssl(
            *("req", "-x509", "-config", "other.cnf", "-extensions", "ext"),
            *("-CA", "ca.crt", "-CAkey", "ca.key", "-days", "1"),
            *("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-384", "-noenc"),
            *("-keyout", "other.key", "-out", "other.crt"),
            cwd=directory,
        )
        self.assertEqual(signed.returncode, 0, signed.stderr)
        return verify_code_of_handshake(
            ca=directory / "ca.crt",
            certificate=directory / "other.crt",
            key=directory / "other.key",
        )

    def test_the_ca_may_sign_for_a_name_under_a_host(self):
        self.assertIsNone(self.handshake_with_a_kept_ca("DNS:v1.api.example.com"))

    def test_the_ca_may_not_sign_for_another_name(self):
        # The codes are X509_V_ERR_PERMITTED_VIOLATION and
        # X509_V_ERR_EXCLUDED_VIOLATION of OpenSSL.
        cases = {
            "other name": ("DNS:api.example.org", 47),
            "IPv4 address": ("IP:192.0.2.1", 48),
            "IPv6 address": ("IP:2001:db8::1", 48),
        }
        for label, (name, code) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.handshake_with_a_kept_ca(name), code)

    def test_the_name_constraints_are_critical(self):
        der = ssl.PEM_cert_to_DER_cert(self.certificates.ca_certificate)
        # The OID of nameConstraints (2.5.29.30), then the BOOLEAN true of
        # the field critical, in DER.
        self.assertIn(bytes.fromhex("0603551d1e0101ff"), der)

    def test_leaves_no_file_with_the_key_of_the_ca(self):
        with mock.patch.dict(os.environ, {"TMPDIR": str(self.base)}):
            tempfile.tempdir = None
            self.addCleanup(setattr, tempfile, "tempdir", None)
            issue_certificates(hosts=[HostName("api.example.com")])
        self.assertEqual(sorted(path.name for path in self.base.iterdir()), ["ca.crt"])

    def test_reports_a_failure_of_openssl(self):
        with (
            mock.patch("shutil.which", return_value=shutil.which("false")),
            self.assertRaisesRegex(CommandError, "^openssl failed to issue a certificate: "),
        ):
            issue_certificates(hosts=[HostName("api.example.com")])

    def test_reports_a_missing_openssl(self):
        with (
            mock.patch("shutil.which", return_value=None),
            self.assertRaisesRegex(
                CommandError, "^the tools need the command openssl to issue certificates$"
            ),
        ):
            issue_certificates(hosts=[HostName("api.example.com")])


if __name__ == "__main__":
    unittest.main()
