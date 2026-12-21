"""#460: with MCM_PAIRED_ONLY on, every listener beyond this machine is the encrypted port or is refused:
the admin UI and the chart's Ingress included. Status names a listener the switch does not yet cover."""
from __future__ import annotations

import copy
import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from .identity_support import cli, free_port
from .test_chart_455 import CHART, HELM, one, render
from .test_status_455 import READY

REPO = Path(__file__).resolve().parents[1]
needs_helm = pytest.mark.skipif(HELM is None, reason="no helm; the chart is rendered in CI")


def _oldpath():
    from mcm_engine import oldpath

    return oldpath


# ---- the admin UI ----

@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.7", "kb.example.org"])
def test_with_the_setting_on_the_admin_ui_beyond_this_machine_is_refused_and_the_fix_is_named(host):
    said = _oldpath().admin_refusal(host, on=True)
    assert "--host 127.0.0.1" in said and "MCM_ADMIN_HOST" in said and "no login" in said
    assert "ssh -L" in said and "kubectl port-forward" in said, "how to reach it from another machine"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_with_the_setting_on_the_admin_ui_on_this_machine_is_served(host):
    assert _oldpath().admin_refusal(host, on=True) == ""


def test_with_the_setting_off_the_admin_ui_is_not_refused_anywhere_and_is_warned_about_beyond_this_machine():
    oldpath = _oldpath()
    assert oldpath.admin_refusal("0.0.0.0", on=False) == ""
    assert oldpath.admin_warning("127.0.0.1") == ""
    said = oldpath.admin_warning("0.0.0.0")
    assert "no login" in said and "6.0.0" in said and "--host 127.0.0.1" in said


class Admin:
    """`mcm-engine admin` on a scratch SQLite store."""

    def __init__(self, tmp: Path, host: str, env: dict | None = None):
        self.port = free_port()
        from mcm_engine.replay_queries import open_context

        (tmp / "mcm-engine.yaml").write_text("project_name: t\ndb_path: t.db\n", encoding="utf-8")
        open_context(str(tmp / "t.db"))  # admin refuses a store that is not there (#474)
        self.log = tmp / f"admin-{self.port}.log"
        self.out = self.log.open("w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "mcm_engine.cli", "admin", "--config", str(tmp / "mcm-engine.yaml"),
             "--project-root", str(tmp), "--host", host, "--port", str(self.port)],
            cwd=str(tmp), env={**os.environ, "PYTHONUNBUFFERED": "1", "MCM_ALLOWED_HOSTS": "127.0.0.1", **(env or {})},
            stdout=self.out, stderr=subprocess.STDOUT)

    def text(self) -> str:
        self.out.flush()
        return self.log.read_text(encoding="utf-8", errors="replace")

    def listening(self, seconds: float = 60) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and self.proc.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return True
            except OSError:
                time.sleep(0.1)
        return False

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=20)
        self.out.close()

    def __enter__(self) -> "Admin":
        assert self.listening(), self.text()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


def _get(port: int, path: str):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        conn.request("GET", path)
        reply = conn.getresponse()
        return reply.status, dict(reply.getheaders()), reply.read()
    finally:
        conn.close()


def test_the_admin_ui_does_not_start_beyond_this_machine_with_the_setting_on(tmp_path):
    admin = Admin(tmp_path, "0.0.0.0", {"MCM_PAIRED_ONLY": "1"})
    try:
        assert admin.proc.wait(timeout=60) == 2, admin.text()
        said = admin.text()
        assert "--host 127.0.0.1" in said and "Traceback" not in said
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", admin.port), timeout=1).close()
    finally:
        admin.stop()


def test_the_admin_ui_says_so_when_the_setting_is_not_a_yes_or_a_no(tmp_path):
    admin = Admin(tmp_path, "127.0.0.1", {"MCM_PAIRED_ONLY": "perhaps"})
    try:
        assert admin.proc.wait(timeout=60) == 2, admin.text()
        assert "MCM_PAIRED_ONLY" in admin.text() and "Traceback" not in admin.text()
    finally:
        admin.stop()


@pytest.mark.parametrize("on", ["0", "1"])
def test_in_both_positions_the_admin_ui_is_served_on_this_machine_and_says_what_it_is(tmp_path, on):
    with Admin(tmp_path, "127.0.0.1", {"MCM_PAIRED_ONLY": on}) as admin:
        status, headers, body = _get(admin.port, "/")
        assert status == 200 and b"<html" in body.lower()
        assert headers.get("Mcm-Listener") == "admin"
        assert "no login" not in admin.text(), "nothing to warn about on this machine"


def test_with_the_setting_off_the_admin_ui_still_starts_beyond_this_machine_and_warns(tmp_path):
    with Admin(tmp_path, "0.0.0.0", {"MCM_PAIRED_ONLY": "0"}) as admin:
        assert _get(admin.port, "/healthz")[0] == 200
        said = admin.text()
        assert "no login" in said and "6.0.0" in said


# ---- status names what the switch does not yet cover ----

def _status():
    from mcm_engine import status

    return status


def _with(**changes) -> dict:
    said = copy.deepcopy(READY)
    said["listeners"].setdefault("admin", {"port": 8090, "up": False, "beyond_this_machine": False})
    for path, value in changes.items():
        at = said
        *parents, last = path.split("__")
        for key in parents:
            at = at[key]
        at[last] = value
    return said


def test_an_installation_with_nothing_open_has_nothing_uncovered():
    status = _status()
    assert status.uncovered(_with()) == []
    assert status.next_step(_with()).done


def test_an_admin_ui_open_beyond_this_machine_is_named_and_is_the_next_step():
    status = _status()
    said = _with(listeners__admin__up=True, listeners__admin__beyond_this_machine=True)
    assert status.uncovered(said) == [{"listener": "admin", "port": 8090}]
    step = status.next_step(said)
    assert not step.done and "admin UI" in step.text and "8090" in step.text and "--host 127.0.0.1" in step.text
    text = status.render({**said, "uncovered": status.uncovered(said), "next": step.text, "ready": step.done})
    assert "Admin UI port 8090: up, and open beyond this machine with no login" in text
    assert text.splitlines()[-1].startswith("Next step: ")


def test_an_admin_ui_on_this_machine_is_reported_and_is_not_a_step():
    status = _status()
    said = _with(listeners__admin__up=True)
    assert status.uncovered(said) == [] and status.next_step(said).done
    text = status.render({**said, "uncovered": [], "next": "nothing.", "ready": True})
    assert "Admin UI port 8090: up, on this machine only" in text


def test_plain_http_beyond_this_machine_is_uncovered_too_and_comes_first():
    status = _status()
    said = _with(listeners__plain__beyond_this_machine=True, listeners__admin__up=True,
                 listeners__admin__beyond_this_machine=True)
    assert status.uncovered(said) == [{"listener": "plain", "port": 8080}, {"listener": "admin", "port": 8090}]
    assert "admin UI" not in status.next_step(said).text, "the old address is dealt with first"


def test_no_admin_ui_is_not_mentioned_in_the_report():
    status = _status()
    text = status.render({**_with(), "uncovered": [], "next": "nothing.", "ready": True})
    assert "Admin UI" not in text


def _local_address() -> bool:
    from mcm_engine.transport import _local_ipv4s

    return bool(_local_ipv4s())


def test_status_finds_a_running_admin_ui_and_says_whether_it_is_open_beyond_this_machine(tmp_path):
    if not _local_address():
        pytest.skip("this machine has no address but loopback")
    (tmp_path / "wide").mkdir()
    (tmp_path / "near").mkdir()
    ports = ("--port", str(free_port()), "--tls-port", str(free_port()))
    with Admin(tmp_path / "wide", "0.0.0.0") as wide, Admin(tmp_path / "near", "127.0.0.1") as near:
        said = json.loads(cli(tmp_path / "wide", "status", "--json", *ports, "--admin-port", str(wide.port)).stdout)
        assert said["listeners"]["admin"] == {"port": wide.port, "up": True, "beyond_this_machine": True}
        assert {"listener": "admin", "port": wide.port} in said["uncovered"]
        said = json.loads(cli(tmp_path / "wide", "status", "--json", *ports, env={"MCM_ADMIN_PORT": str(near.port)}).stdout)
        assert said["listeners"]["admin"] == {"port": near.port, "up": True, "beyond_this_machine": False}
        assert said["uncovered"] == []


def test_a_program_on_the_admin_port_that_is_not_the_admin_ui_is_not_called_one(tmp_path):
    (tmp_path / "mcm-engine.yaml").write_text("project_name: t\ndb_path: t.db\n", encoding="utf-8")
    other = socket.socket()
    other.bind(("0.0.0.0", 0))
    other.listen(8)
    try:
        said = json.loads(cli(tmp_path, "status", "--json", "--port", str(free_port()), "--tls-port", str(free_port()),
                              "--admin-port", str(other.getsockname()[1])).stdout)
    finally:
        other.close()
    assert said["listeners"]["admin"]["up"] is False and said["uncovered"] == []


# ---- the chart ----

def _env(docs) -> dict:
    return one(docs, "ConfigMap")["data"]


@needs_helm
def test_the_chart_leaves_the_setting_alone_by_default():
    docs = render()
    assert "MCM_PAIRED_ONLY" not in _env(docs)
    assert {p["name"] for p in one(docs, "Service")["spec"]["ports"]} == {"http", "encrypted"}


@needs_helm
def test_with_the_setting_on_the_chart_publishes_the_encrypted_port_only():
    docs = render("mcm.pairedOnly=true")
    env = _env(docs)
    assert env["MCM_PAIRED_ONLY"] == "1" and env["MCM_PLAIN_HOST"] == "127.0.0.1"
    assert [p["name"] for p in one(docs, "Service")["spec"]["ports"]] == ["encrypted"]
    assert not [d for d in docs if d["kind"] == "Ingress"]


@needs_helm
def test_with_the_setting_on_an_ingress_to_plain_http_is_not_rendered_and_the_reason_is_given():
    said = render("mcm.pairedOnly=true", "ingress.enabled=true", ok=False)
    assert "ingress.passthrough" in said and "plain HTTP" in said and "key" in said


@needs_helm
@pytest.mark.parametrize("sets", [(), ("mcm.pairedOnly=true",), ("service.port=0",)])
def test_an_ingress_that_passes_the_connection_through_goes_to_the_encrypted_port(sets):
    docs = render("ingress.enabled=true", "ingress.passthrough=true", *sets)
    ingress = one(docs, "Ingress")
    backends = [p["backend"]["service"]["port"] for r in ingress["spec"]["rules"] for p in r["http"]["paths"]]
    assert backends == [{"number": 8443}]
    assert "tls" not in ingress["spec"], "the Ingress holds no certificate of its own"


@needs_helm
def test_an_ingress_cannot_both_pass_through_and_hold_a_certificate():
    said = render("ingress.enabled=true", "ingress.passthrough=true", "ingress.tls[0].secretName=x",
                  "ingress.tls[0].hosts[0]=kb.example.org", ok=False)
    assert "ingress.tls" in said and "its own key" in said


@needs_helm
def test_with_the_setting_off_an_ingress_to_plain_http_still_renders_and_the_notes_say_it_will_not_in_6():
    docs = render("ingress.enabled=true")
    ingress = one(docs, "Ingress")
    assert ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]["port"] == {"number": 8080}
    ran = subprocess.run([HELM, "install", "kb", str(CHART), "--dry-run=client", "--set", "postgresql.auth.password=pw",
                          "--set", "ingress.enabled=true"], capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stderr
    assert "6.0.0" in ran.stdout and "ingress.passthrough" in ran.stdout


def test_the_chart_readme_says_what_a_terminating_ingress_does_to_the_key():
    readme = (CHART / "README.md").read_text(encoding="utf-8")
    for want in ("mcm.pairedOnly", "ingress.passthrough", "its own key"):
        assert want in readme, want


# ---- the Compose example and the notes ----

def test_the_example_gives_the_setting_to_the_admin_ui_as_well_as_the_server():
    import yaml

    doc = yaml.safe_load((REPO / "examples" / "docker-compose.yml").read_text(encoding="utf-8"))
    for service in ("mcm-engine", "mcm-admin"):
        assert doc["services"][service]["environment"]["MCM_PAIRED_ONLY"] == "${MCM_PAIRED_ONLY:-}", service


def test_the_notes_run_as_6_without_the_admin_container_and_say_why():
    import importlib.util

    spec = importlib.util.spec_from_file_location("readme_steps", REPO / "scripts" / "readme_steps.py")
    readme_steps = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(readme_steps)
    assert "--scale mcm-admin=0" in readme_steps.steps("upgrade-try-6")
    readme = " ".join((REPO / "README.md").read_text(encoding="utf-8").split())
    assert "the admin UI's container does not start" in readme
