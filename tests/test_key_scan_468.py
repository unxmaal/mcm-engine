"""#468: the scan for a leaked private key counts private bytes only, never bytes the certificate also holds."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from .identity_support import leaks, new_key, secrets_of


def certificate(key, name: str) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import NameOID

    who = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(who).issuer_name(who).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now)
            .not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def loaded(path):
    from cryptography.hazmat.primitives import serialization

    return serialization.load_pem_private_key(path.read_bytes(), None)


@pytest.mark.parametrize("kind", ["p256", "rsa"])
def test_a_keys_own_certificate_and_request_are_never_a_leak(tmp_path, kind):
    for i in range(12 if kind == "p256" else 2):
        path, csr = new_key(tmp_path, f"k{kind}{i}", kind=kind)
        key = loaded(path)
        # A name of every length moves the public key through every base64 phase in the certificate.
        public = csr + "".join(certificate(key, "n" * n) for n in range(1, 7))
        assert leaks(public, secrets_of(path)) == [], f"key {i}: public bytes were counted as the private key"


@pytest.mark.parametrize("kind", ["p256", "rsa"])
def test_the_private_key_in_any_form_is_still_found(tmp_path, kind):
    from cryptography.hazmat.primitives import serialization

    path, _ = new_key(tmp_path, f"s{kind}", kind=kind)
    key, secrets = loaded(path), secrets_of(path)
    pem = path.read_text(encoding="ascii")
    der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    numbers = key.private_numbers()
    scalar = numbers.private_value if kind == "p256" else numbers.d
    assert secrets and all(len(s) >= 24 for s in secrets), "nothing short enough to match by chance"
    for form in (pem, pem.replace("\n", "\r\n"), der.hex(), f"{scalar:x}", str(scalar)):
        assert leaks(f"log line: {form} end", secrets), form[:20]
    body = [ln for ln in pem.splitlines() if ln and not ln.startswith("-----")]
    # P-256: the scalar spans the first two lines. RSA: the modulus comes first and is public; the end is private.
    private = body[:2] if kind == "p256" else body[-4:-1]
    assert all(leaks(ln, secrets) for ln in private), "the lines that hold private bytes each count alone"
