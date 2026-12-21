"""The server's own identity (#433): a key made once, a certificate remade from it, and the pin a client trusts."""
from __future__ import annotations

import hashlib
import ipaddress
import os
import secrets
import stat
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Mapping, Optional

from .tunables import env_int

KEY, CERT = "server.key", "server.crt"
CERT_DAYS = env_int("MCM_TLS_CERT_DAYS", 90)
RENEW_DAYS = env_int("MCM_TLS_RENEW_DAYS", 30)
RENEW_CHECK = env_int("MCM_TLS_RENEW_CHECK", 3600)
PLAIN_OFF_RELEASE = "6.0.0"
LOCAL_NAMES = ("localhost", "127.0.0.1", "::1")
_SKEW = timedelta(days=1)
_CONTAINER_MARKS = ("/.dockerenv", "/run/.containerenv")


class IdentityError(Exception):
    """The server's key cannot be used; the message names the file and never its content."""


@dataclass(frozen=True)
class Identity:
    home: Path
    key: Path
    cert: Path
    pin: str
    made_key: bool
    made_cert: bool
    names: tuple


def directory(env: Optional[Mapping[str, str]] = None) -> Path:
    named = (os.environ if env is None else env).get("MCM_IDENTITY_DIR", "").strip()
    return Path(named) if named else Path.home() / ".mcm-engine" / "identity"


def pin_of(public_key) -> str:
    """The one form of the pin: sha256 of the key's Subject Public Key Info, in hex."""
    from cryptography.hazmat.primitives import serialization

    spki = public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return "sha256:" + hashlib.sha256(spki).hexdigest()


def pin_of_der(cert_der: bytes) -> str:
    from cryptography import x509

    return pin_of(x509.load_der_x509_certificate(cert_der).public_key())


def _without_ps_modules() -> dict:
    """PowerShell 7's module path, inherited, stops Windows PowerShell loading its own modules."""
    return {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}


def _powershell(script: str, path: Path, what: str) -> list[str]:
    ran = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True,
                         text=True, timeout=60, env={**_without_ps_modules(), "IDENTITY_ACL_PATH": str(path)})
    lines = [ln.strip() for ln in ran.stdout.splitlines() if ln.strip()]
    if ran.returncode != 0 or not lines:
        said = " ".join(ran.stderr.split())[:300]
        raise IdentityError(f"{what} {path} could not be determined (powershell exit {ran.returncode}): {said}")
    return lines


def _windows_sids(path: Path) -> tuple[str, list[str]]:
    """This user's SID, then the SID of every allow entry on the path, read as SIDs with no name lookup."""
    lines = _powershell(
        "$ErrorActionPreference='Stop'; $p = $env:IDENTITY_ACL_PATH;"
        "[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value;"
        "if ([System.IO.Directory]::Exists($p)) { $acl = [System.IO.DirectoryInfo]::new($p).GetAccessControl() }"
        " else { $acl = [System.IO.FileInfo]::new($p).GetAccessControl() };"
        "foreach ($r in $acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])) {"
        " if ($r.AccessControlType -eq 'Allow') { $r.IdentityReference.Value } }", path, "who may read")
    return lines[0], lines[1:]


def others_can_read(path: Path) -> list[str]:
    """Who besides this user may open the file; an answer that cannot be had is an error, not an empty list."""
    try:
        mode = path.stat().st_mode
    except OSError as e:
        raise IdentityError(f"who may read {path} could not be determined: {e.strerror or type(e).__name__}") from None
    if sys.platform == "win32":
        me, allowed = _windows_sids(path)
        return sorted({sid for sid in allowed if sid != me})
    loose = stat.S_IMODE(mode) & 0o077
    return [f"mode {stat.S_IMODE(mode):04o}"] if loose else []


def private(path: Path) -> None:
    """Leave the file or directory open to this user alone."""
    if sys.platform == "win32":
        me, allowed = _windows_sids(path)
        grant = f"*{me}:(OI)(CI)F" if path.is_dir() else f"*{me}:F"
        steps = [["/inheritance:r", "/grant:r", grant], *(["/remove", f"*{sid}"] for sid in set(allowed) - {me})]
        for step in steps:
            ran = subprocess.run(["icacls", str(path), *step], capture_output=True, text=True, timeout=60)
            if ran.returncode != 0:
                raise IdentityError(f"{path} could not be made private to its user (icacls exit {ran.returncode})")
        return
    os.chmod(path, 0o700 if path.is_dir() else 0o600)


def _kept_private(path: Path) -> None:
    if others_can_read(path):
        private(path)
        still = others_can_read(path)
        if still:
            raise IdentityError(f"{path} can be read by others ({', '.join(still)}) and could not be made private")


def _unusable(path: Path, why: str) -> IdentityError:
    return IdentityError(
        f"the server key {path} {why}. It was left as it is and no new key was made. Restore the file, or run "
        "`mcm-engine identity replace --yes`, after which every client must re-trust the server.")


def _load(path: Path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        raw = path.read_bytes()
    except OSError as e:
        raise _unusable(path, f"cannot be read ({e.strerror or type(e).__name__})") from None
    try:
        key = serialization.load_pem_private_key(raw, None)
    except Exception:
        raise _unusable(path, "is not a readable private key") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise _unusable(path, "is not a P-256 key, the only kind this server makes")
    return key


def _make_key(home: Path, path: Path) -> bool:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    temp = home / f".{KEY}.{secrets.token_hex(8)}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(pem)
        private(temp)
        try:
            os.link(temp, path)
        except FileExistsError:
            return False
        except OSError:
            return _make_key_in_place(path, pem)
        return True
    finally:
        temp.unlink(missing_ok=True)


def _make_key_in_place(path: Path, pem: bytes) -> bool:
    """Where the filesystem has no hard links: still only one maker, by exclusive create."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "wb") as out:
        private(path)
        out.write(pem)
    return True


def _wanted(names: Iterable[str]) -> tuple:
    out = set(LOCAL_NAMES)
    for raw in names:
        name = (raw or "").strip()
        if name.startswith("["):
            name = name[1:].split("]", 1)[0]
        elif name.count(":") == 1:
            name = name.split(":", 1)[0]
        if name and "*" not in name and name not in ("0.0.0.0", "::"):
            out.add(name.lower())
    return tuple(sorted(out))


def _split(names: Iterable[str]) -> tuple[list, list]:
    hosts, addrs = [], []
    for name in names:
        try:
            addrs.append(ipaddress.ip_address(name))
        except ValueError:
            hosts.append(name)
    return hosts, addrs


def _covers(cert, names: tuple) -> bool:
    from cryptography import x509

    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return False
    have = {n.lower() for n in san.get_values_for_type(x509.DNSName)}
    have |= {str(a) for a in san.get_values_for_type(x509.IPAddress)}
    hosts, addrs = _split(names)
    return set(hosts) <= have and {str(a) for a in addrs} <= have


def _current(path: Path, key, names: tuple, now: datetime) -> bool:
    from cryptography import x509

    try:
        cert = x509.load_pem_x509_certificate(path.read_bytes())
    except (OSError, ValueError):
        return False
    return (pin_of(cert.public_key()) == pin_of(key.public_key())
            and cert.not_valid_before_utc <= now
            and cert.not_valid_after_utc - now > timedelta(days=RENEW_DAYS)
            and _covers(cert, names))


def _make_cert(path: Path, key, names: tuple, now: datetime) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import NameOID

    hosts, addrs = _split(names)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mcm-engine")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - _SKEW)
            .not_valid_after(now + timedelta(days=CERT_DAYS))
            .add_extension(x509.SubjectAlternativeName([*map(x509.DNSName, hosts), *map(x509.IPAddress, addrs)]),
                           critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    temp = path.with_name(f".{CERT}.{secrets.token_hex(8)}")
    temp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    os.replace(temp, path)


def ensure(home: Path, *, names: Iterable[str] = (), now: Optional[datetime] = None) -> Identity:
    """The key, made only when no file is there, and a certificate from it that is current for names."""
    home, now, wanted = Path(home), now or datetime.now(timezone.utc), _wanted(names)
    made_home = not home.exists()
    home.mkdir(parents=True, exist_ok=True)
    if made_home:
        private(home)
    key_path, cert_path = home / KEY, home / CERT
    made_key = not key_path.exists() and _make_key(home, key_path)
    _kept_private(key_path)
    key = _load(key_path)
    made_cert = not _current(cert_path, key, wanted, now)
    if made_cert:
        _make_cert(cert_path, key, wanted, now)
    return Identity(home, key_path, cert_path, pin_of(key.public_key()), made_key, made_cert, wanted)


def pin(home: Path) -> str:
    """The pin of the key that is there; reading it never makes one."""
    path = Path(home) / KEY
    if not path.exists():
        raise IdentityError(f"no server key yet in {home}: it is made on the server's first start")
    return pin_of(_load(path).public_key())


def replace(home: Path, *, names: Iterable[str] = (), now: Optional[datetime] = None) -> Identity:
    """A new key in place of the old one. Every client must then re-trust the server."""
    home = Path(home)
    (home / KEY).unlink(missing_ok=True)
    (home / CERT).unlink(missing_ok=True)
    return ensure(home, names=names, now=now)


def renew(ident: Identity, context, *, now: Optional[datetime] = None) -> bool:
    """Remake the certificate when it is due and hand it to a live listener; new connections get it."""
    again = ensure(ident.home, names=ident.names, now=now)
    if again.pin != ident.pin:
        raise IdentityError(f"the server key {ident.key} changed while the server runs; restart the server")
    if again.made_cert:
        context.load_cert_chain(str(again.cert), str(again.key))
    return again.made_cert


def _in_container() -> bool:
    return bool(os.environ.get("KUBERNETES_SERVICE_HOST")) or any(os.path.exists(m) for m in _CONTAINER_MARKS)


def _on_a_mount(path: Path) -> bool:
    here = Path(os.path.abspath(path))
    return any(os.path.ismount(p) for p in (here, *here.parents) if p != Path(p.anchor))


def survives(home: Path, *, container: Optional[bool] = None, mount: Optional[bool] = None) -> str:
    """Empty when the key will outlive this process's surroundings; else what to say at start."""
    container = _in_container() if container is None else container
    mount = _on_a_mount(home) if mount is None else mount
    if not container or mount:
        return ""
    return (f"the server key in {home} will not survive this container being replaced: no volume is mounted "
            "there. Mount a volume at that path, or set MCM_IDENTITY_DIR to a path on one. Until then every "
            "client must re-trust the server after each replacement.")
