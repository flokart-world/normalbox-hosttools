"""Issues a CA and the certificates of hosts.

Each call creates a new CA and deletes its private key after it signs the
certificates of the hosts. So no file holds the key, and no later
certificate can come from the CA.
"""

import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..errors import CommandError
from ..host_name import HostName

VALIDITY_IN_DAYS = 365
_CA_COMMON_NAME = "normalbox"
# RFC 5280 limits a serial number to 20 octets (section 4.1.2.2). 16 random
# octets stay within the limit, with 1 more octet when the first one has its
# highest bit set.
_NUM_SERIAL_BYTES = 16
_CA_CONFIG_FILE = "ca.cnf"
_CA_KEY_FILE = "ca.key"
_CA_CERTIFICATE_FILE = "ca.crt"
_SITE_CONFIG_FILE = "site.cnf"
_SITE_KEY_FILE = "site.key"
_SITE_REQUEST_FILE = "site.csr"
_SITE_CERTIFICATE_FILE = "site.crt"
# -noenc needs OpenSSL 3.0 or later.
_KEY_OPTIONS = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-384", "-noenc")

_CA_CONFIG = """\
[req]
prompt = no
distinguished_name = dn
x509_extensions = ext
[dn]
CN = {common_name}
[ext]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign
subjectKeyIdentifier = hash
nameConstraints = critical,{name_constraints}
"""
# The excluded ranges cover each IPv4 and IPv6 address, because a permitted
# dNSName does not restrict an iPAddress in subjectAltName (RFC 5280,
# section 4.2.1.10).
_EXCLUDED_ADDRESSES = "excluded;IP:0.0.0.0/0.0.0.0,excluded;IP:0:0:0:0:0:0:0:0/0:0:0:0:0:0:0:0"

_SITE_CONFIG = """\
[req]
prompt = no
distinguished_name = dn
[dn]
CN = {host}
[ext]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:{host}
authorityKeyIdentifier = keyid
"""


@dataclass(frozen=True)
class CertificateAndKey:
    """The certificate of a site and its private key, in PEM."""

    certificate: str
    key: str


@dataclass(frozen=True)
class SiteCredentialSet:
    """The certificate of a CA, and the certificate and the private key of each site, in PEM."""

    ca_certificate: str
    sites: Mapping[HostName, CertificateAndKey]


def _run_openssl(openssl_path: str, *args: str | Path, cwd: Path) -> None:
    result = subprocess.run(
        [openssl_path, *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True
    )
    if result.returncode != 0:
        raise CommandError(f"openssl failed to issue a certificate: {result.stderr.strip()}")


def issue_certificates(*, hosts: Sequence[HostName]) -> SiteCredentialSet:
    """Returns a new CA and a certificate for each of `hosts`.

    The CA may sign only for `hosts` and the names under them. The
    certificates expire after `VALIDITY_IN_DAYS` days. Raises CommandError
    when the command openssl is missing or fails.
    """
    openssl_path = shutil.which("openssl")
    if openssl_path is None:
        raise CommandError("the tools need the command openssl to issue certificates")
    with tempfile.TemporaryDirectory(prefix="normalbox-ca-") as directory_name:
        directory = Path(directory_name)
        name_constraints = ",".join(
            [*(f"permitted;DNS:{host}" for host in hosts), _EXCLUDED_ADDRESSES]
        )
        (directory / _CA_CONFIG_FILE).write_text(
            _CA_CONFIG.format(common_name=_CA_COMMON_NAME, name_constraints=name_constraints)
        )
        _run_openssl(
            openssl_path,
            *("req", "-x509", "-config", _CA_CONFIG_FILE, *_KEY_OPTIONS),
            *("-keyout", _CA_KEY_FILE, "-out", _CA_CERTIFICATE_FILE),
            *("-days", str(VALIDITY_IN_DAYS)),
            cwd=directory,
        )
        certificates_and_keys = {}
        for host in hosts:
            (directory / _SITE_CONFIG_FILE).write_text(_SITE_CONFIG.format(host=host))
            _run_openssl(
                openssl_path,
                *("req", "-new", "-config", _SITE_CONFIG_FILE, *_KEY_OPTIONS),
                *("-keyout", _SITE_KEY_FILE, "-out", _SITE_REQUEST_FILE),
                cwd=directory,
            )
            _run_openssl(
                openssl_path,
                *("x509", "-req", "-in", _SITE_REQUEST_FILE),
                *("-CA", _CA_CERTIFICATE_FILE, "-CAkey", _CA_KEY_FILE),
                *("-set_serial", f"0x{secrets.token_hex(_NUM_SERIAL_BYTES)}"),
                *("-days", str(VALIDITY_IN_DAYS)),
                *("-extfile", _SITE_CONFIG_FILE, "-extensions", "ext"),
                *("-out", _SITE_CERTIFICATE_FILE),
                cwd=directory,
            )
            certificates_and_keys[host] = CertificateAndKey(
                certificate=(directory / _SITE_CERTIFICATE_FILE).read_text(),
                key=(directory / _SITE_KEY_FILE).read_text(),
            )
        return SiteCredentialSet(
            ca_certificate=(directory / _CA_CERTIFICATE_FILE).read_text(),
            sites=certificates_and_keys,
        )
