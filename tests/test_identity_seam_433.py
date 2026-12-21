"""On every system the hook is built for: the server's key is private, and a Go client pins it (#433)."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from .identity_support import REPO, Served

HOOK = REPO / "hook"
T0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes; Windows is checked by its access list below")
windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows access lists; POSIX modes are checked above")


@posix
def test_the_key_is_private_to_its_user_by_mode(tmp_path):
    from mcm_engine import identity

    ident = identity.ensure(tmp_path / "id", now=T0)
    assert stat.S_IMODE(ident.key.stat().st_mode) == 0o600
    assert stat.S_IMODE(ident.key.parent.stat().st_mode) == 0o700
    assert identity.others_can_read(ident.key) == []
    ident.key.chmod(0o644)
    assert identity.others_can_read(ident.key) != [], "the check sees a loose key"
    identity.ensure(tmp_path / "id", now=T0)
    assert stat.S_IMODE(ident.key.stat().st_mode) == 0o600, "a loose key is tightened at start"


@windows
def test_the_key_is_private_to_its_user_by_access_list(tmp_path):
    from mcm_engine import identity

    ident = identity.ensure(tmp_path / "id", now=T0)
    assert identity.others_can_read(ident.key) == []
    subprocess.run(["icacls", str(ident.key), "/grant", "*S-1-5-32-545:R"], check=True, capture_output=True)
    assert identity.others_can_read(ident.key) != [], "the check sees a key the Users group can read"
    identity.ensure(tmp_path / "id", now=T0)
    assert identity.others_can_read(ident.key) == [], "a loose key is tightened at start"


def test_the_privacy_check_fails_closed_when_it_cannot_read_the_answer(tmp_path):
    from mcm_engine import identity

    with pytest.raises(identity.IdentityError):
        identity.others_can_read(tmp_path / "absent.key")


def _go(*args: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(["go", "test", "-timeout", "240s", "-count=1", "-v", "-run", "TestPinned", "./...", *args], cwd=str(HOOK),
                          env={**os.environ, **env}, capture_output=True, text=True, timeout=600)


@pytest.mark.skipif(shutil.which("go") is None, reason="no Go toolchain; the pinning client is not exercised")
def test_a_go_client_with_only_the_standard_library_pins_the_real_server(tmp_path):
    from mcm_engine import identity

    listed = subprocess.run(["go", "list", "-deps", "-test", "-f", "{{if not .Standard}}{{.ImportPath}}{{end}}", "."],
                            cwd=str(HOOK), capture_output=True, text=True, timeout=600)
    assert listed.returncode == 0, listed.stderr
    assert all("mcm-engine/hook" in line for line in listed.stdout.split()), listed.stdout
    other = identity.ensure(tmp_path / "other", now=T0).pin
    with Served(tmp_path) as up:
        pin = identity.pin(up.identity)
        ran = _go(env={"IDENTITY_SEAM_URL": f"https://127.0.0.1:{up.tls_port}", "IDENTITY_SEAM_PIN": pin,
                       "IDENTITY_SEAM_OTHER_PIN": other})
        log = up.stop()
    out = ran.stdout + ran.stderr
    assert ran.returncode == 0, out
    for name in ("TestPinnedClientTalksToTheRealServer", "TestPinnedClientSendsNothingToAnotherKey",
                 "TestPinnedClientRefusesAnotherKeyOnTheRealServer"):
        assert f"--- PASS: {name}" in out, out
    assert "GET /api/v1/capabilities" in log, "the request under the right pin arrived"
    assert "wrong-pin-probe" not in log, "nothing was sent under the wrong pin"


@pytest.mark.skipif(shutil.which("go") is None, reason="no Go toolchain; the pinning client is not exercised")
def test_the_go_seam_tests_say_so_when_no_server_was_given():
    ran = _go(env={"IDENTITY_SEAM_URL": "", "IDENTITY_SEAM_PIN": "", "IDENTITY_SEAM_OTHER_PIN": ""})
    out = ran.stdout + ran.stderr
    assert ran.returncode == 0, out
    assert "--- SKIP: TestPinnedClientTalksToTheRealServer" in out
    assert "--- PASS: TestPinnedClientSendsNothingToAnotherKey" in out, "the self-contained case always runs"
