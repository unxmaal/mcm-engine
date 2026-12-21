"""Shared by the #433 tests: a real server process, a client that pins, and a scan for key material."""
from __future__ import annotations

import base64
import hashlib
import http.client
import weakref
import json
import os
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RefusedPin(Exception):
    pass


def pinned(port: int, pin: str, *, host: str = "127.0.0.1", maximum=None, cert=None) -> http.client.HTTPSConnection:
    """An open connection to a server whose key matches pin; nothing is sent before the check."""
    from mcm_engine import identity

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    if cert is not None:
        ctx.load_cert_chain(str(cert[0]), str(cert[1]))
    if maximum is not None:
        ctx.maximum_version = maximum
    conn = http.client.HTTPSConnection(host, port, context=ctx, timeout=20)
    conn.connect()
    seen = identity.pin_of_der(conn.sock.getpeercert(binary_form=True))
    if seen != pin:
        conn.close()
        raise RefusedPin(f"server key changed or unknown: {seen}")
    _OPEN.append((port, weakref.ref(conn)))
    return conn


_OPEN: list = []


def close_all(port: int) -> None:
    """Close what the tests left open to a port: a server told to stop waits on a TLS client that never hangs up."""
    for entry in [e for e in _OPEN if e[0] == port or e[1]() is None]:
        _OPEN.remove(entry)
        if entry[0] == port and entry[1]() is not None:
            entry[1]().close()


def get(conn, path: str) -> tuple[int, bytes]:
    conn.request("GET", path)
    reply = conn.getresponse()
    return reply.status, reply.read()


def serial(conn) -> int:
    from cryptography import x509

    return x509.load_der_x509_certificate(conn.sock.getpeercert(binary_form=True)).serial_number


class Served:
    """`mcm-engine serve` on a scratch store and a scratch identity directory."""

    def __init__(self, tmp: Path, *, host: str = "127.0.0.1", tls: bool = True, env: dict | None = None,
                 transport: str = "streamable-http", config: str = ""):
        self.tmp, self.host = tmp, host
        self.identity = tmp / "identity"
        self.port, self.tls_port = free_port(), (free_port() if tls else 0)
        self.log = tmp / "serve.log"
        (tmp / "mcm-engine.yaml").write_text("project_name: t\ndb_path: t.db\n" + config, encoding="utf-8")
        # A short grace: a connection a test forgot costs a second at stop, not the wait below (#446).
        child = {**os.environ, "MCM_IDENTITY_DIR": str(self.identity), "PYTHONUNBUFFERED": "1",
                 "MCM_STOP_GRACE": "2", **(env or {})}
        self.out = self.log.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "mcm_engine.cli", "serve", "--config", str(tmp / "mcm-engine.yaml"),
             "--project-root", str(tmp), "--host", host, "--port", str(self.port), "--tls-port", str(self.tls_port),
             "--transport", transport],
            cwd=str(tmp), env=child, stdout=self.out, stderr=subprocess.STDOUT)

    def wait(self, seconds: float = 60) -> "Served":
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(f"serve exited {self.proc.returncode}:\n{self.text()}")
            try:
                for port in [p for p in (self.port, self.tls_port) if p]:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return self
            except OSError:
                time.sleep(0.1)
        raise AssertionError(f"serve did not listen:\n{self.text()}")

    def text(self) -> str:
        self.out.flush()
        return self.log.read_text(encoding="utf-8", errors="replace")

    def stop(self) -> str:
        close_all(getattr(self, "tls_port", 0))
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=20)
        self.out.close()
        return self.log.read_text(encoding="utf-8", errors="replace")

    def __enter__(self) -> "Served":
        return self.wait()

    def __exit__(self, *exc) -> None:
        self.stop()


def secrets_of(key_path: Path) -> list[str]:
    """Forms a private key could leak in: the PEM body lines that hold private bytes, its DER in base64 and hex,
    its scalar in hex and decimal. A line of public-key bytes alone is in the certificate too, so it is not one (#468)."""
    from cryptography.hazmat.primitives import serialization

    pem = key_path.read_bytes()
    key = serialization.load_pem_private_key(pem, None)
    der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    numbers = key.private_numbers()
    scalar = numbers.private_value if hasattr(numbers, "private_value") else numbers.d
    body = [ln for ln in pem.decode("ascii").splitlines() if ln and not ln.startswith("-----")]
    lines, at = [], 0
    for ln in body:
        raw = der[at:at + len(ln) * 3 // 4]
        at += len(raw)
        # A few characters would match by chance; the whole key in base64 and hex is listed below anyway.
        if raw not in public and len(ln) >= 24:
            lines.append(ln)
    return lines + [base64.b64encode(der).decode("ascii"), der.hex(), f"{scalar:064x}", f"{scalar:x}", str(scalar)]


def leaks(text: str, secrets: list[str]) -> list[str]:
    flat = "".join(text.split())
    return [s for s in secrets if s in text or s in flat]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def new_key(tmp: Path, name: str = "client", *, kind: str = "p256"):
    """A new private key on disk and a certificate request signed by it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1()) if kind == "p256" else rsa.generate_private_key(65537, 2048)
    path = tmp / f"{name}.key"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])).sign(key, hashes.SHA256()))
    return path, csr.public_bytes(serialization.Encoding.PEM).decode("ascii")


def csr_for(key_path: Path) -> str:
    """A certificate request signed by a key already on disk."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization

    key = serialization.load_pem_private_key(Path(key_path).read_bytes(), None)
    csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([])).sign(key, hashes.SHA256())
    return csr.public_bytes(serialization.Encoding.PEM).decode("ascii")


def cli(tmp: Path, *args: str, identity: Path | None = None, stdin: str | None = None,
        env: dict | None = None) -> subprocess.CompletedProcess:
    """One mcm-engine command against the scratch store a Served server uses."""
    child = {**os.environ, "MCM_IDENTITY_DIR": str(identity or tmp / "identity"), **(env or {})}
    return subprocess.run([sys.executable, "-m", "mcm_engine.cli", *args, "--config", str(tmp / "mcm-engine.yaml"),
                           "--project-root", str(tmp)], cwd=str(tmp), env=child, input=stdin, capture_output=True,
                          text=True, timeout=120)


def send(conn, method: str, path: str, body=None, headers: dict | None = None) -> tuple[int, dict]:
    raw = None if body is None else (body if isinstance(body, (bytes, str)) else json.dumps(body))
    conn.request(method, path, body=raw, headers={"content-type": "application/json", **(headers or {})})
    reply = conn.getresponse()
    text = reply.read().decode("utf-8", "replace")
    try:
        said = json.loads(text)
    except ValueError:
        said = {"_text": text}
    return reply.status, said if isinstance(said, dict) else {"_value": said}


class Client:
    """A client enrolled with a real server: its key, its certificate, and what the server called it."""

    def __init__(self, up: "Served", name: str = "t", *, into: Path | None = None):
        from mcm_engine import clients, identity

        self.up, self.dir = up, into or up.tmp
        ran = cli(up.tmp, "pair", "--name", name, "--url", f"https://127.0.0.1:{up.tls_port}", identity=up.identity)
        assert ran.returncode == 0, ran.stderr
        self.pairing = ran.stdout.strip()
        self.said = ran.stderr
        pair = clients.parse_pairing(self.pairing)
        assert pair.pin == identity.pin(up.identity)
        self.key, csr = new_key(self.dir, f"client-{name}")
        conn = pinned(up.tls_port, pair.pin)
        self.status, self.reply = send(conn, "POST", "/api/v1/enroll", {"token": pair.token, "csr": csr})
        conn.close()
        assert self.status == 200, self.reply
        self.cert = self.dir / f"client-{name}.crt"
        self.cert.write_text(self.reply["certificate"], encoding="ascii")
        self.id, self.name, self.token = self.reply["client"]["id"], self.reply["client"]["name"], pair.token

    def open(self) -> http.client.HTTPSConnection:
        from mcm_engine import identity

        return pinned(self.up.tls_port, identity.pin(self.up.identity), cert=(self.cert, self.key))


def identity_others(path) -> list[str]:
    """Who besides this user may open a file, as the server itself reads it on this system."""
    from mcm_engine import identity

    return identity.others_can_read(Path(path))
