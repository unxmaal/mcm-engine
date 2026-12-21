"""On every system the hook is built for: the signing key is private, and a Go client enrolls and calls (#438)."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from .identity_support import REPO, Served, cli

HOOK = REPO / "hook"
T0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes; Windows is checked by its access list below")
windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows access lists; POSIX modes are checked above")
needs_go = pytest.mark.skipif(shutil.which("go") is None, reason="no Go toolchain; the enrolling client is not exercised")


@posix
def test_the_signing_key_is_private_to_its_user_by_mode(tmp_path):
    from mcm_engine import identity

    identity.ensure(tmp_path / "id", now=T0)
    signer = identity.ensure_signer(tmp_path / "id", now=T0)
    assert stat.S_IMODE(signer.key.stat().st_mode) == 0o600
    signer.key.chmod(0o644)
    assert identity.others_can_read(signer.key) != [], "the check sees a loose key"
    identity.ensure_signer(tmp_path / "id", now=T0)
    assert stat.S_IMODE(signer.key.stat().st_mode) == 0o600, "a loose signing key is tightened at start"


@windows
def test_the_signing_key_is_private_to_its_user_by_access_list(tmp_path):
    from mcm_engine import identity

    identity.ensure(tmp_path / "id", now=T0)
    signer = identity.ensure_signer(tmp_path / "id", now=T0)
    assert identity.others_can_read(signer.key) == []
    subprocess.run(["icacls", str(signer.key), "/grant", "*S-1-5-32-545:R"], check=True, capture_output=True)
    assert identity.others_can_read(signer.key) != [], "the check sees a key the Users group can read"
    identity.ensure_signer(tmp_path / "id", now=T0)
    assert identity.others_can_read(signer.key) == [], "a loose signing key is tightened at start"


def _go(env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(["go", "test", "-timeout", "240s", "-count=1", "-v", "-run", "TestEnroll", "./..."], cwd=str(HOOK),
                          env={**os.environ, **env}, capture_output=True, text=True, timeout=600)


@needs_go
def test_a_go_client_with_only_the_standard_library_enrolls_and_calls_the_real_server(tmp_path):
    from mcm_engine import identity

    other = identity.ensure(tmp_path / "other", now=T0).pin
    with Served(tmp_path) as up:
        made = cli(tmp_path, "pair", "--name", "go-seam", "--url", f"https://127.0.0.1:{up.tls_port}")
        assert made.returncode == 0, made.stderr
        ran = _go({"ENROLL_SEAM_PAIRING": made.stdout.strip(), "ENROLL_SEAM_OTHER_PIN": other})
        listed = cli(tmp_path, "clients", "list").stdout
        log = up.stop()
    out = ran.stdout + ran.stderr
    assert ran.returncode == 0, out
    for name in ("TestEnrolledClientCallsTheRealServer", "TestEnrollSendsNoTokenToAnotherKey",
                 "TestEnrollReadsAPairingStringAndRefusesAnythingElse"):
        assert f"--- PASS: {name}" in out, out
    assert "go-seam" in listed
    assert '"GET /api/v1/capabilities HTTP/1.1" 200' in log and '"GET /api/v1/capabilities HTTP/1.1" 401' in log
    assert "wrong-pin-probe" not in log, "nothing was sent under the wrong pin"
    assert made.stdout.strip() not in out and made.stdout.strip().split(".", 1)[1] not in log


@needs_go
def test_the_go_enrollment_tests_say_so_when_no_server_was_given():
    ran = _go({"ENROLL_SEAM_PAIRING": "", "ENROLL_SEAM_OTHER_PIN": ""})
    out = ran.stdout + ran.stderr
    assert ran.returncode == 0, out
    assert "--- SKIP: TestEnrolledClientCallsTheRealServer" in out
    assert "--- PASS: TestEnrollSendsNoTokenToAnotherKey" in out, "the self-contained case always runs"
