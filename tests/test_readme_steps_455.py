"""#455: the README's quick start and its upgrade notes are run as they are written.

The runs need Docker and an image of this checkout: set MCM_TEST_IMAGE to one (CI's build-image job does,
with the image it has just built). Without it those tests skip and the checks on the text still run."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from mcm_engine import hookbin

from .identity_support import Client, Served, free_port, send

REPO = Path(__file__).resolve().parents[1]
IMAGE = os.environ.get("MCM_TEST_IMAGE", "")
OLD_IMAGE = os.environ.get("MCM_TEST_OLD_IMAGE", "ghcr.io/unxmaal/mcm-engine:5.4.0")
QUICK = ("quickstart-server", "quickstart-client-install", "quickstart-pair", "quickstart-restart")
UPGRADE = ("upgrade-backup", "upgrade-server", "upgrade-pair", "upgrade-count", "upgrade-close", "upgrade-try-6",
           "back-client", "back-server")
# What a reader is told they need: Docker on the server, curl and a shell's own tools on the client.
TOLD = {"cd", "cp", "docker", "curl", "grep", "sed", "shasum", "chmod", "mkdir", "mv", "uname", "tr", "mcm-hook"}

_spec = importlib.util.spec_from_file_location("readme_steps", REPO / "scripts" / "readme_steps.py")
readme_steps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(readme_steps)

needs_image = pytest.mark.skipif(
    not IMAGE or shutil.which("docker") is None or shutil.which("go") is None,
    reason="set MCM_TEST_IMAGE to an image of this checkout (needs docker and go); CI's build-image job runs these")


# ---- the text ----

def test_every_step_the_tests_run_is_in_the_readme_once():
    have = readme_steps.blocks()
    assert set(QUICK) | set(UPGRADE) | {"quickstart-mcp-json"} == set(have)
    assert all(lang == "sh" for name, (lang, _) in have.items() if name != "quickstart-mcp-json")


def test_a_step_named_twice_is_an_error():
    twice = "<!-- steps: a -->\n```sh\ntrue\n```\n" * 2
    with pytest.raises(ValueError):
        readme_steps.blocks(twice)
    assert subprocess.run(["python3", str(REPO / "scripts" / "readme_steps.py"), "no-such-step"],
                          capture_output=True).returncode == 1


def _commands(script: str) -> set[str]:
    words = set()
    for line in script.splitlines():
        line = re.sub(r"\$\([^)]*\)", "", line)
        for part in re.split(r"\|", line):
            tokens = [t for t in part.split() if not re.fullmatch(r"[A-Za-z_]+=.*", t)]
            if tokens:
                words.add(tokens[0])
    for inner in re.findall(r"\$\(([^)]*)\)", script):
        words |= _commands(inner)
    return words


def test_no_step_uses_a_program_the_reader_was_not_told_to_have():
    for name in QUICK + UPGRADE:
        used = _commands(readme_steps.steps(name))
        assert used <= TOLD, f"{name} runs {sorted(used - TOLD)}"


def test_the_server_is_only_ever_run_through_its_container_in_these_steps():
    """A reader with Docker and no Python can follow every step: mcm-engine is never run on the host."""
    for name in QUICK + UPGRADE:
        for line in readme_steps.steps(name).splitlines():
            for part in line.split("|"):
                if re.search(r"mcm-engine (pair|status|clients|identity|serve)\b", part):
                    assert "docker compose exec" in part, f"{name}: {line}"


def test_the_command_form_in_the_readme_is_the_one_install_hook_prints():
    said = json.loads(readme_steps.blocks()["quickstart-mcp-json"][1])
    assert said == hookbin.mcp_snippet("mcm-hook")


def test_the_download_lines_name_the_files_a_release_has():
    lines = readme_steps.steps("quickstart-client-install")
    assert hookbin.RELEASE_URL.removesuffix("/download") + "/latest/download" in lines
    assert f'"$base/{hookbin.SUMS}"' in lines and '"$base/mcm-hook-$os-$arch"' in lines
    unix = [(o, a) for o, a in hookbin.TARGETS if o != "windows"]
    assert unix and all(hookbin.asset_name(o, a) == f"mcm-hook-{o}-{a}" for o, a in unix)
    assert {o for o, _ in unix} == {"linux", "darwin"} and {a for _, a in unix} == {"amd64", "arm64"}


def test_the_examples_keep_the_key_on_a_volume_and_publish_only_the_encrypted_port():
    import yaml

    doc = yaml.safe_load((REPO / "examples" / "docker-compose.yml").read_text(encoding="utf-8"))
    engine = doc["services"]["mcm-engine"]
    assert engine["volumes"] == ["identity:/home/mcm/identity"] and "identity" in doc["volumes"]
    assert engine["ports"] == ["${PUBLISH_ENCRYPTED:-8443}:8443"]
    assert "MCM_PUBLIC_URL" in engine["environment"] and "127.0.0.1" in engine["environment"]["MCM_PLAIN_HOST"]
    assert doc["services"]["mcm-admin"]["ports"] == ["${PUBLISH_ADMIN:-127.0.0.1:8090}:8090"]
    old = yaml.safe_load((REPO / "examples" / "docker-compose.old-address.yml").read_text(encoding="utf-8"))
    assert old["services"]["mcm-engine"]["ports"] == ["${PUBLISH_PLAIN:-8080}:8080"]
    assert old["services"]["mcm-engine"]["environment"]["MCM_PLAIN_HOST"] == "0.0.0.0"
    example = (REPO / "examples" / ".env.example").read_text(encoding="utf-8")
    assert "MCM_PUBLIC_URL=https://localhost:8443" in example


# ---- the address clients are given is let in ----

def test_the_host_of_the_public_address_is_let_past_the_host_check(tmp_path):
    with Served(tmp_path, env={"MCM_PUBLIC_URL": "https://kb.example.org:8443"}) as up:
        me = Client(up, "laptop")
        for host, want in (("kb.example.org:8443", 200), ("kb.example.org", 200), ("other.example.org:8443", 421)):
            conn = me.open()
            assert send(conn, "GET", "/api/v1/capabilities", headers={"Host": host})[0] == want, host
            conn.close()


def test_without_a_public_address_that_host_is_refused(tmp_path):
    with Served(tmp_path) as up:
        conn = Client(up, "laptop").open()
        assert send(conn, "GET", "/api/v1/capabilities", headers={"Host": "kb.example.org:8443"})[0] == 421
        conn.close()


# ---- the runs ----

class Stack:
    """A scratch copy of examples/ and a scratch user, with the published ports and the project name its own."""

    def __init__(self, tmp: Path, dist: Path):
        self.root, self.home = tmp / "clone", tmp / "user"
        self.examples = self.root / "examples"
        self.examples.mkdir(parents=True)
        (self.home / ".local" / "bin").mkdir(parents=True)
        self.tls, self.plain, self.admin = free_port(), free_port(), free_port()
        self.project = f"mcm455-{os.getpid()}-{self.tls}"
        docker_config = os.environ.get("DOCKER_CONFIG") or str(Path.home() / ".docker")
        self.env = {
            "PATH": f"{self.home / '.local' / 'bin'}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"), "DOCKER_CONFIG": docker_config,
            "COMPOSE_PROJECT_NAME": self.project, "ENGINE_IMAGE": IMAGE, "OLD_ENGINE_IMAGE": OLD_IMAGE,
            "PUBLISH_ENCRYPTED": f"127.0.0.1:{self.tls}", "PUBLISH_PLAIN": f"127.0.0.1:{self.plain}",
            "PUBLISH_ADMIN": f"127.0.0.1:{self.admin}", "MCM_PUBLIC_URL": f"https://127.0.0.1:{self.tls}",
            "POSTGRES_PASSWORD": "scratch", "ALLOWED_HOSTS": "127.0.0.1", "HOOK_RELEASE": dist.as_uri(),
            **{k: os.environ[k] for k in ("DOCKER_HOST", "TMPDIR") if k in os.environ},
        }

    def new_examples(self) -> None:
        for name in ("docker-compose.yml", "docker-compose.old-address.yml", ".env.example"):
            shutil.copy(REPO / "examples" / name, self.examples / name)

    def sh(self, script: str, *, cwd: Path | None = None, check: bool = True, env: dict | None = None):
        ran = subprocess.run(["sh", "-eu", "-c", script], cwd=str(cwd or self.examples), env={**self.env, **(env or {})},
                             capture_output=True, text=True, timeout=900)
        if check:
            assert ran.returncode == 0, f"{script}\n--- stdout\n{ran.stdout[-3000:]}\n--- stderr\n{ran.stderr[-3000:]}"
        return ran

    def steps(self, *names: str, **kw):
        """The named steps as the README has them; one that starts with `cd examples` is run from the clone."""
        script = readme_steps.steps(*names)
        return self.sh(script, cwd=self.root if script.startswith("cd examples\n") else self.examples, **kw)

    def status(self) -> dict:
        return json.loads(self.sh("docker compose exec -T mcm-engine mcm-engine status --json").stdout)

    def settled(self, want, seconds: float = 30) -> dict:
        """The server's status once `want(status)` holds: its counts are written a moment after the request."""
        deadline = time.monotonic() + seconds
        while True:
            said = self.status()
            if want(said) or time.monotonic() > deadline:
                assert want(said), json.dumps(said, indent=1)
                return said
            time.sleep(1)

    def pin(self) -> str:
        return self.sh("docker compose exec -T mcm-engine mcm-engine identity pin").stdout.strip()

    def hook_status(self) -> dict:
        return json.loads(self.sh("mcm-hook status --json", check=False).stdout)

    def agent_call(self, name: str, arguments: dict) -> str:
        """One tool call the way an MCP host makes it from the command form the README gives."""
        entry = json.loads(readme_steps.blocks()["quickstart-mcp-json"][1])["mcpServers"]["mcm-engine"]
        lines = [{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
                      "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
                 {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}]
        proc = subprocess.Popen([shutil.which(entry["command"], path=self.env["PATH"]), *entry["args"]],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                cwd=str(self.home), env=self.env)
        try:
            for message in lines:
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()
            answer = None
            for line in proc.stdout:
                if line.strip() and json.loads(line).get("id") == 1:
                    answer = json.loads(line)
                    break
        finally:
            proc.stdin.close()
            proc.wait(timeout=60)
        assert answer and "result" in answer, proc.stderr.read()[-2000:]
        assert not answer["result"].get("isError"), answer
        return answer["result"]["content"][0]["text"]

    def old_call(self, name: str, arguments: dict) -> str:
        """One tool call the way a 5.4.0 client made it: MCP over plain HTTP at the published port."""
        conn = http.client.HTTPConnection("127.0.0.1", self.plain, timeout=120)
        headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}

        def ask(body, session=None):
            conn.request("POST", "/mcp", body=json.dumps(body),
                         headers={**headers, **({"mcp-session-id": session} if session else {})})
            reply = conn.getresponse()
            return reply.status, reply.getheader("mcp-session-id"), reply.read().decode("utf-8")

        try:
            status, session, text = ask({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "old", "version": "0"}}})
            assert status == 200 and session, (status, text[:300])
            ask({"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
            status, _, text = ask({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": name, "arguments": arguments}}, session)
            assert status == 200 and '"isError":true' not in text.replace(" ", ""), (status, text[:400])
            return text
        finally:
            conn.close()

    def old_address_open(self) -> bool:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.plain, timeout=5)
            conn.request("GET", "/healthz")
            return conn.getresponse().status == 200
        except OSError:
            return False

    def logs(self) -> str:
        return self.sh("docker compose logs --no-color mcm-engine 2>&1 | tail -80", check=False).stdout

    def logs_say(self, text: str, within: float = 60.0) -> str:
        """The engine's log once it says ``text``: a container that was just recreated has not spoken yet when `up` gives up."""
        deadline = time.monotonic() + within
        while True:
            said = self.logs()
            if text in said or time.monotonic() > deadline:
                return said if text in said else said + "\n" + self.sh("docker compose ps -a", check=False).stdout
            time.sleep(1)

    def down(self) -> None:
        self.sh("docker compose down -v --remove-orphans", check=False)


@pytest.fixture(scope="module")
def dist(tmp_path_factory):
    out = tmp_path_factory.mktemp("release455")
    hookbin.build(REPO / "hook", out, version="9.9.9-test", targets=[hookbin.host_target()])
    return out


@pytest.fixture
def stack(tmp_path, dist):
    s = Stack(tmp_path, dist)
    yield s
    s.down()


@needs_image
def test_the_quick_start_as_written_gives_a_paired_client_that_outlives_the_container(stack):
    stack.new_examples()
    first = stack.steps("quickstart-server")
    assert "Next step: pair the first client" in first.stdout, first.stdout
    stack.steps("quickstart-client-install")
    paired = stack.steps("quickstart-pair")
    assert "this client: paired as \"laptop\" and accepted by the server" in paired.stdout, paired.stdout
    pin = stack.pin()

    stack.agent_call("add_knowledge", {"topic": "quick-start-455", "summary": "written over the paired link"})
    assert "quick-start-455" in stack.agent_call("search", {"query": "quick-start-455"})
    said = stack.settled(lambda s: s["paths"]["paired"]["requests"] >= 2)
    assert said["paths"]["plain_remote"]["requests"] == 0 and said["clients"]["paired"] == 1
    assert said["identity"]["survives_restart"] is True and said["listeners"]["plain"]["beyond_this_machine"] is False
    assert said["ready"] is True, said["next"]
    assert not stack.old_address_open(), "plain HTTP is not published by the quick start"

    again = stack.steps("quickstart-restart")
    assert "server key: matches the pin" in again.stdout and "accepted by the server" in again.stdout
    assert stack.pin() == pin, "the container was replaced and the server's key is the same"
    assert "quick-start-455" in stack.agent_call("search", {"query": "quick-start-455"})


@needs_image
def test_the_upgrade_notes_as_written_take_a_5_4_0_installation_to_the_paired_link_and_back(stack):
    # A 5.4.0 installation, started the way its README said, with a client at the old address.
    shutil.copy(REPO / "tests" / "fixtures" / "compose_5_4_0.yml", stack.examples / "docker-compose.yml")
    (stack.examples / ".env").write_text("POSTGRES_PASSWORD=scratch\nALLOWED_HOSTS=127.0.0.1\n", encoding="utf-8")
    stack.sh("docker compose -f examples/docker-compose.yml --env-file examples/.env up -d --wait", cwd=stack.root)
    stack.old_call("add_knowledge", {"topic": "kept-from-5-4-0", "summary": "written by a 5.4.0 server"})

    stack.steps("upgrade-backup")
    assert (stack.examples / "before-paired-link.dump").stat().st_size > 1000
    stack.new_examples()  # stands for `git pull`: the one thing the notes ask for that a test cannot do

    # Step 2: the store is upgraded in place and the old address still serves.
    stack.steps("upgrade-server")
    assert "kept-from-5-4-0" in stack.old_call("search", {"query": "kept-from-5-4-0"})
    said = stack.settled(lambda s: s["paths"]["plain_remote"]["requests"] >= 1)
    assert said["listeners"]["encrypted"]["up"] and said["listeners"]["plain"]["beyond_this_machine"]
    assert said["clients"]["paired"] == 0 and "pair the first client" in said["next"]
    text = stack.sh("docker compose exec -T mcm-engine mcm-engine status").stdout
    assert re.search(r"Old address \(plain HTTP from another machine\): \d+ requests? since", text), text
    pin = stack.pin()

    # Step 3: one client moves.
    stack.steps("quickstart-client-install", "upgrade-pair")
    assert stack.hook_status()["path"] == "paired"
    assert "kept-from-5-4-0" in stack.agent_call("search", {"query": "kept-from-5-4-0"})
    said = stack.settled(lambda s: s["paths"]["paired"]["requests"] >= 1)
    assert "still uses the old address" in said["next"], said["next"]

    # Step 4: counted again, the old address shows nothing while the paired link is used.
    stack.steps("upgrade-count")
    stack.agent_call("search", {"query": "kept-from-5-4-0"})
    said = stack.settled(lambda s: s["paths"]["paired"]["requests"] >= 1)
    assert said["paths"]["plain_remote"]["requests"] == 0
    assert "No client has used the old address".lower() in said["next"].lower() and "MCM_PLAIN_HOST" in said["next"]

    # Step 5: closed.
    closed = stack.steps("upgrade-close")
    assert "ready for 6.0.0" in closed.stdout, closed.stdout
    assert not stack.old_address_open()
    assert stack.pin() == pin and stack.hook_status()["accepted"] is True

    # Step 6: as 6.0.0 will run. The paired client does not notice; the old address does not start.
    six = stack.steps("upgrade-try-6")
    assert "refused (MCM_PAIRED_ONLY is on)" in six.stdout, six.stdout
    assert "kept-from-5-4-0" in stack.agent_call("search", {"query": "kept-from-5-4-0"})
    admin = stack.sh("docker compose run --rm --no-deps mcm-admin", check=False, env={"MCM_PAIRED_ONLY": "1"})
    assert admin.returncode == 2 and "--host 127.0.0.1" in admin.stderr, admin.stderr  # #460
    refused = stack.sh("docker compose -f docker-compose.yml -f docker-compose.old-address.yml up -d --wait "
                       "--wait-timeout 60", check=False, env={"MCM_PAIRED_ONLY": "1"})
    assert refused.returncode != 0, "with the setting on, the server started with plain HTTP published"
    said = stack.logs_say("--plain-host 127.0.0.1")
    assert "--plain-host 127.0.0.1" in said, said

    # The way back: the client, then the release.
    stack.steps("back-client")
    assert stack.hook_status()["path"] == "none"
    stack.steps("back-server")
    assert "kept-from-5-4-0" in stack.old_call("search", {"query": "kept-from-5-4-0"})
    version = stack.sh("docker compose exec -T mcm-engine mcm-engine --version 2>&1 || true").stdout
    image = stack.sh("docker compose ps --format '{{.Image}}' mcm-engine").stdout.strip()
    assert image == OLD_IMAGE, (image, version)
