"""Shared by the #433 tests: a real server process, a client that pins, and a scan for key material."""
from __future__ import annotations

import base64
import hashlib
import http.client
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


def pinned(port: int, pin: str, *, host: str = "127.0.0.1", maximum=None) -> http.client.HTTPSConnection:
    """An open connection to a server whose key matches pin; nothing is sent before the check."""
    from mcm_engine import identity

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    if maximum is not None:
        ctx.maximum_version = maximum
    conn = http.client.HTTPSConnection(host, port, context=ctx, timeout=20)
    conn.connect()
    seen = identity.pin_of_der(conn.sock.getpeercert(binary_form=True))
    if seen != pin:
        conn.close()
        raise RefusedPin(f"server key changed or unknown: {seen}")
    return conn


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
        child = {**os.environ, "MCM_IDENTITY_DIR": str(self.identity), "PYTHONUNBUFFERED": "1", **(env or {})}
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
    """Forms a private key could leak in: its PEM body lines, its DER in base64 and hex, its scalar in hex."""
    from cryptography.hazmat.primitives import serialization

    pem = key_path.read_bytes()
    key = serialization.load_pem_private_key(pem, None)
    der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    scalar = key.private_numbers().private_value
    lines = [ln for ln in pem.decode("ascii").splitlines() if ln and not ln.startswith("-----")]
    return lines + [base64.b64encode(der).decode("ascii"), der.hex(), f"{scalar:064x}", f"{scalar:x}", str(scalar)]


def leaks(text: str, secrets: list[str]) -> list[str]:
    flat = "".join(text.split())
    return [s for s in secrets if s in text or s in flat]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
