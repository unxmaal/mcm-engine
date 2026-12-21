"""#455: `mcm-engine status` says where an installation stands and what to do next, in plain words."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

from .identity_support import Client, Served, cli, free_port

REPO = Path(__file__).resolve().parent.parent

NAMES = re.compile(r"MCM_[A-Z_]+|--[a-z][a-z-]+")
JARGON = re.compile(r"\b(TLS|mTLS|SSL|SPKI|X\.?509|certificates?|CA|CSR|handshake|cipher|PKI)\b", re.I)

READY = {
    "version": "5.4.0", "paired_only": False, "paired_only_from": "6.0.0",
    "address": {"url": "https://kb.example.org:8443", "source": "MCM_PUBLIC_URL"},
    "listeners": {"encrypted": {"port": 8443, "up": True, "holds_key": True},
                  "plain": {"port": 8080, "up": True, "beyond_this_machine": False}},
    "identity": {"dir": "/home/mcm/identity", "pin": "sha256:" + "a" * 64, "survives_restart": True, "why": ""},
    "clients": {"registry": True, "paired": 2, "revoked": 1, "last_seen_at": 1_800_000_000},
    "paths": {"paired": {"requests": 40, "last_seen_at": 1_800_000_000, "since": 1_799_000_000},
              "plain_remote": {"requests": 0, "last_seen_at": None, "since": 1_799_000_000},
              "plain_local": {"requests": 3, "last_seen_at": 1_799_999_000, "since": 1_799_000_000}},
    "now": 1_800_000_060,
}


def _status():
    from mcm_engine import status
    return status


def _with(**changes) -> dict:
    said = copy.deepcopy(READY)
    for dotted, value in changes.items():
        at = said
        *path, last = dotted.split("__")
        for key in path:
            at = at[key]
        at[last] = value
    return said


def test_a_finished_installation_has_nothing_left_to_do():
    step = _status().next_step(READY)
    assert step.done and "ready for 6.0.0" in step.text


@pytest.mark.parametrize("changes, wants", [
    ({"listeners__plain__up": False, "listeners__encrypted__up": False}, ["not running", "mcm-engine serve"]),
    ({"listeners__encrypted__up": False}, ["encrypted port", "MCM_TLS_PORT"]),
    ({"listeners__encrypted__holds_key": False}, ["another program", "8443"]),
    ({"identity__survives_restart": False, "identity__why": "no volume is mounted there"},
     ["volume", "/home/mcm/identity"]),
    ({"address__source": "guess_in_container"}, ["MCM_PUBLIC_URL"]),
    ({"clients__paired": 0, "clients__revoked": 0}, ["mcm-engine pair", "mcm-hook pair"]),
    ({"paths__plain_remote__requests": 7, "paths__plain_remote__last_seen_at": 1_799_999_990},
     ["old address", "mcm-engine pair", "--reset-counts"]),
    ({"listeners__plain__beyond_this_machine": True}, ["MCM_PLAIN_HOST=127.0.0.1", "6.0.0"]),
])
def test_the_next_step_is_the_first_thing_still_to_do(changes, wants):
    step = _status().next_step(_with(**changes))
    assert not step.done
    for want in wants:
        assert want in step.text, step.text


def test_an_old_address_seen_idle_for_less_than_a_day_is_not_yet_called_unused():
    """No request in ten minutes is not evidence that every client has moved."""
    status = _status()
    young = _with(listeners__plain__beyond_this_machine=True, paths__plain_remote__since=READY["now"] - 600)
    step = status.next_step(young)
    assert not step.done and "10 minutes" in step.text and "a day" in step.text and "MCM_PLAIN_HOST" in step.text
    assert "Close it" not in step.text
    old = _with(listeners__plain__beyond_this_machine=True, paths__plain_remote__since=READY["now"] - status.WATCH_S)
    assert "Close it" in status.next_step(old).text
    never = _with(listeners__plain__beyond_this_machine=True, paths__plain_remote__since=None)
    assert "Close it" not in status.next_step(never).text


def test_a_server_that_does_not_answer_is_reported_with_the_ports_that_were_tried():
    step = _status().next_step(_with(listeners__plain__up=False, listeners__encrypted__up=False))
    assert "8080" in step.text and "8443" in step.text and "--port" in step.text and "--tls-port" in step.text


def test_the_steps_come_in_the_order_they_have_to_be_done():
    """A server with no clients and the old address in use is told to pair before it is told to close the port."""
    said = _with(clients__paired=0, paths__plain_remote__requests=7, listeners__plain__beyond_this_machine=True)
    assert "mcm-engine pair" in _status().next_step(said).text
    said = _with(paths__plain_remote__requests=7, listeners__plain__beyond_this_machine=True)
    assert "old address" in _status().next_step(said).text
    said = _with(identity__survives_restart=False, clients__paired=0)
    assert "volume" in _status().next_step(said).text, "a key that will be lost is mended before anyone trusts it"


def test_the_words_are_plain():
    status = _status()
    texts = [status.render(READY)]
    for changes in ({"listeners__encrypted__up": False}, {"identity__survives_restart": False},
                    {"clients__paired": 0}, {"paths__plain_remote__requests": 7},
                    {"listeners__plain__beyond_this_machine": True}, {"address__source": "guess_in_container"},
                    {"address__source": "guess"},
                    {"listeners__plain__up": False, "listeners__encrypted__up": False},
                    {"listeners__encrypted__holds_key": False}, {"paired_only": True}):
        texts.append(status.render(_with(**changes)))
    for text in texts:
        text = NAMES.sub("", text)
        assert not JARGON.search(text), JARGON.search(text).group(0) + " in:\n" + text
        assert text.rstrip().splitlines()[-1].startswith("Next step: ")


def test_the_report_names_each_thing_the_issue_asks_for():
    text = _status().render(_with(paths__plain_remote__requests=7, paths__plain_remote__last_seen_at=1_799_999_990))
    for want in ("Encrypted port 8443: up", "Plain port 8080: up", "survives a restart", "2 paired", "1 revoked",
                 "Old address", "7 requests", "Paired link: 40 requests", "https://kb.example.org:8443"):
        assert want in text, text


def test_no_address_and_no_name_of_a_client_machine_is_in_the_report(tmp_path):
    with Served(tmp_path) as up:
        Client(up, "laptop")
        ran = cli(tmp_path, "status", "--json", "--port", str(up.port), "--tls-port", str(up.tls_port))
    said = json.loads(ran.stdout)
    assert set(said["paths"]) == {"paired", "plain_remote", "plain_local"}
    assert all(set(v) == {"requests", "last_seen_at", "since"} for v in said["paths"].values())
    assert set(said["clients"]) == {"registry", "paired", "revoked", "last_seen_at"}


def test_status_of_a_running_server_and_of_one_that_is_stopped(tmp_path):
    with Served(tmp_path) as up:
        ports = ("--port", str(up.port), "--tls-port", str(up.tls_port))
        first = json.loads(cli(tmp_path, "status", "--json", *ports).stdout)
        assert first["listeners"]["encrypted"] == {"port": up.tls_port, "up": True, "holds_key": True}
        assert first["listeners"]["plain"] == {"port": up.port, "up": True, "beyond_this_machine": False}
        assert first["identity"]["pin"].startswith("sha256:") and first["identity"]["survives_restart"] is True
        assert first["clients"]["paired"] == 0 and first["ready"] is False
        assert "mcm-engine pair" in first["next"]
        Client(up, "laptop")
        text = cli(tmp_path, "status", *ports, env={"MCM_PUBLIC_URL": "https://kb.example.org:8443"})
        assert text.returncode == 0, text.stderr
        assert "Clients: 1 paired" in text.stdout and "Next step: " in text.stdout
        assert not JARGON.search(NAMES.sub("", text.stdout)), text.stdout
    after = cli(tmp_path, "status", "--json", *ports)
    assert after.returncode == 0, after.stderr
    said = json.loads(after.stdout)
    assert said["listeners"]["encrypted"]["up"] is False and said["listeners"]["plain"]["up"] is False
    assert "not running" in said["next"]


@pytest.mark.gauntlet("nothing-and-failed-return-the-same-value", site="src/mcm_engine/status.py:_key_at:except")
def test_a_port_another_program_holds_is_not_taken_for_the_server(tmp_path):
    """No key shown has three causes, and the report tells them apart: another server, a program that is not
    one, and nothing there."""
    import socket

    (tmp_path / "other").mkdir()
    deaf = socket.socket()
    deaf.bind(("127.0.0.1", 0))
    deaf.listen(1)
    closed = free_port()
    with Served(tmp_path) as up, Served(tmp_path / "other") as other:
        def look(tls_port):
            return json.loads(cli(tmp_path, "status", "--json", "--port", str(up.port), "--tls-port", str(tls_port)).stdout)

        said = look(other.tls_port)
        assert said["listeners"]["encrypted"] == {"port": other.tls_port, "up": True, "holds_key": False}
        assert "another program" in said["next"]
        said = look(deaf.getsockname()[1])
        assert said["listeners"]["encrypted"]["up"] is True and "another program" in said["next"]
        said = look(closed)
        assert said["listeners"]["encrypted"]["up"] is False
        assert "another program" not in said["next"] and "encrypted port is off" in said["next"]
    deaf.close()


@pytest.mark.gauntlet("each-half-verified-against-its-own-spec-the-seam-against-nothing", site="env:MCM_PORT")
def test_status_looks_at_the_port_the_image_and_the_examples_set(tmp_path):
    """MCM_PORT is set by the image, the Compose example and the chart; status run there reads the same name."""
    with Served(tmp_path) as up:
        said = json.loads(cli(tmp_path, "status", "--json", "--tls-port", str(up.tls_port),
                              env={"MCM_PORT": str(up.port)}).stdout)
        assert said["listeners"]["plain"] == {"port": up.port, "up": True, "beyond_this_machine": False}
    for rel in ("Dockerfile", "examples/docker-compose.yml", "deploy/helm/mcm-engine/templates/configmap.yaml"):
        assert "MCM_PORT" in (REPO / rel).read_text(encoding="utf-8"), rel


def test_status_before_the_first_start_says_to_start_the_server(tmp_path):
    (tmp_path / "mcm-engine.yaml").write_text("project_name: t\ndb_path: t.db\n", encoding="utf-8")
    ran = cli(tmp_path, "status", "--json", "--port", str(free_port()), "--tls-port", str(free_port()))
    assert ran.returncode == 0, ran.stderr
    said = json.loads(ran.stdout)
    assert said["identity"]["pin"] == "" and "mcm-engine serve" in said["next"]
    assert not (tmp_path / "identity").exists(), "looking makes no key"


def test_resetting_the_counts_is_said_and_starts_them_again(tmp_path):
    import http.client

    from mcm_engine import oldpath

    with Served(tmp_path) as up:
        plain = http.client.HTTPConnection("127.0.0.1", up.port, timeout=30)
        plain.request("GET", "/api/v1/capabilities")
        plain.getresponse().read()
        plain.close()
        import time
        time.sleep(oldpath.FLUSH_EVERY + 1)
        ports = ("--port", str(up.port), "--tls-port", str(up.tls_port))
        assert json.loads(cli(tmp_path, "status", "--json", *ports).stdout)["paths"]["plain_local"]["requests"] == 1
        ran = cli(tmp_path, "status", "--reset-counts", *ports)
        assert ran.returncode == 0 and "counts start again from now" in ran.stdout.lower(), ran.stdout
        assert json.loads(cli(tmp_path, "status", "--json", *ports).stdout)["paths"]["plain_local"]["requests"] == 0


def test_the_old_address_in_use_is_what_status_says_until_the_count_is_reset(tmp_path):
    """The count is the store's, so a request the server counted on the old path shows here."""
    from mcm_engine.replay_queries import open_context

    with Served(tmp_path) as up:
        ports = ("--port", str(up.port), "--tls-port", str(up.tls_port))
        Client(up, "laptop")
        open_context(f"sqlite:///{tmp_path / 't.db'}").storage.add_link_use({"plain_remote": 3}, 1_800_000_000)
        env = {"MCM_PUBLIC_URL": "https://kb.example.org:8443"}
        said = json.loads(cli(tmp_path, "status", "--json", *ports, env=env).stdout)
        assert said["paths"]["plain_remote"]["requests"] == 3 and "old address" in said["next"]
        cli(tmp_path, "status", "--reset-counts", *ports, env=env)
        said = json.loads(cli(tmp_path, "status", "--json", *ports, env=env).stdout)
        assert said["paths"]["plain_remote"]["requests"] == 0 and "old address" not in said["next"]
        assert said["ready"] is True, said["next"]
