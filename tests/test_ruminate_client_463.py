"""#463: the review of `mcm-hook ruminate`, with the real binary: two clients at once, the lock and where it is kept,
the key and its file, and the Go judge and the Python judge given the same thousands of settings and replies."""
from __future__ import annotations

import base64
import json
import os
import random
import socket
import subprocess
from pathlib import Path

import pytest

from mcm_engine import ruminate_judge as rj

from .test_mcp_adapter_439 import GO, _scratch_env, _url, binary  # noqa: F401
from .test_ruminate_client_419 import (KEY, POSIX, Judge, Proxy, hook, hook_env, kept, runs_of, served, start_hook,  # noqa: F401
                                       started, want)

pytestmark = pytest.mark.skipif(GO is None, reason="no Go toolchain; the client is not exercised")


def config_dir(env: dict) -> Path:
    home = Path(env["HOME"])
    if os.name == "nt":
        return Path(env["APPDATA"])
    return home / "Library" / "Application Support" if os.uname().sysname == "Darwin" else Path(env["XDG_CONFIG_HOME"])


def test_two_clients_with_their_own_homes_at_once_write_what_one_run_writes(binary, tmp_path, started, want):
    up, store = served(tmp_path, started)
    slow = started(Judge(block_at=3))
    first = start_hook(binary, tmp_path / "home1", _url(up), "run", "--json", judge=slow)
    assert slow.blocked.wait(60)
    second = hook(binary, tmp_path / "home2", _url(up), "run", "--json", judge=started(Judge()))
    assert second.returncode == 0, second.stderr
    slow.block_at = 0
    slow.release.set()
    first.communicate(timeout=60)
    assert first.returncode in (0, 4), "the first was cut off by the test's own judge, or finished"
    again = hook(binary, tmp_path / "home1", _url(up), "run", "--json", judge=started(Judge()))
    assert again.returncode == 0 and kept(store) == want


def test_a_second_run_is_refused_while_one_lives_and_the_next_gets_in_after_a_hard_kill(binary, tmp_path, started):
    up, _ = served(tmp_path, started)
    slow = started(Judge(block_at=1))
    first = start_hook(binary, tmp_path / "home", _url(up), "run", judge=slow)
    assert slow.blocked.wait(60)
    second = hook(binary, tmp_path / "home", _url(up), "run", judge=slow)
    assert second.returncode == 6 and "another run" in second.stderr
    first.kill()
    first.communicate()
    third = hook(binary, tmp_path / "home", _url(up), "run", "--judge", "none")
    assert third.returncode == 0, third.stderr


@pytest.mark.skipif(not POSIX, reason="a home that is not set is a POSIX case; the Go tests cover Windows")
def test_with_no_home_the_run_refuses_and_a_planted_link_in_the_temp_directory_is_not_followed(binary, tmp_path):
    shared, target = tmp_path / "sharedtmp", tmp_path / "someone-elses-file"
    (shared / "mcm-hook").mkdir(parents=True)
    os.symlink(target, shared / "mcm-hook" / "ruminate.lock")
    env = {"PATH": os.environ["PATH"], "TMPDIR": str(shared), "MCM_SERVER_URL": "http://127.0.0.1:1",
           "MCM_RUMINATE_JUDGE_URL": "http://127.0.0.1:1/v1", "MCM_RUMINATE_JUDGE_MODEL": "m"}
    ran = subprocess.run([str(binary), "ruminate", "run"], capture_output=True, text=True, env=env, cwd=str(tmp_path), timeout=60)
    assert ran.returncode == 7 and "no config directory" in ran.stderr and "another run" not in ran.stderr
    assert not target.exists() and not os.path.lexists(target)
    assert sorted(p.name for p in (shared / "mcm-hook").iterdir()) == ["ruminate.lock"]


@pytest.mark.skipif(not POSIX or (POSIX and os.geteuid() == 0), reason="needs a directory this user cannot write to")
def test_a_lock_that_cannot_be_made_is_not_called_another_run(binary, tmp_path):
    home = tmp_path / "home"
    env = hook_env(home, "http://127.0.0.1:1", None, MCM_RUMINATE_JUDGE_URL="http://127.0.0.1:1/v1", MCM_RUMINATE_JUDGE_MODEL="m")
    conf = config_dir(env) / "mcm-hook"
    conf.mkdir(parents=True)
    os.chmod(conf, 0o500)
    try:
        ran = subprocess.run([str(binary), "ruminate", "run"], capture_output=True, text=True, env=env, cwd=str(tmp_path), timeout=60)
    finally:
        os.chmod(conf, 0o700)
    assert ran.returncode == 7 and "cannot be taken" in ran.stderr and "another run on this machine holds" not in ran.stderr


@pytest.mark.skipif(not POSIX, reason="named pipes in the file system are POSIX")
def test_a_key_file_that_is_a_pipe_is_refused_at_once(binary, tmp_path, started):
    up, _ = served(tmp_path, started)
    proxy = started(Proxy(up.port))
    fifo = tmp_path / "keyfifo"
    os.mkfifo(fifo)
    ran = hook(binary, tmp_path / "home", proxy.url, "run", MCM_RUMINATE_JUDGE_URL="http://127.0.0.1:1/v1",
               MCM_RUMINATE_JUDGE_MODEL="m", MCM_RUMINATE_JUDGE_KEY_FILE=str(fifo))
    assert ran.returncode == 3 and "not a regular file" in ran.stderr and proxy.seen == []


@pytest.mark.skipif(not POSIX, reason="file modes are POSIX; the Go tests cover the Windows access list")
def test_a_key_file_others_can_read_is_refused_and_one_kept_private_is_used(binary, tmp_path, started, want):
    up, store = served(tmp_path, started)
    judge = started(Judge())
    path = tmp_path / "key"
    path.write_text(KEY + "\n", encoding="utf-8")
    os.chmod(path, 0o644)
    ran = hook(binary, tmp_path / "home", _url(up), "run", judge=judge, MCM_RUMINATE_JUDGE_KEY_FILE=str(path))
    assert ran.returncode == 3 and "other users" in ran.stderr and KEY not in ran.stdout + ran.stderr and judge.asked == []
    os.chmod(path, 0o600)
    ran = hook(binary, tmp_path / "home", _url(up), "run", judge=judge, MCM_RUMINATE_JUDGE_KEY_FILE=str(path))
    assert ran.returncode == 0 and set(judge.keys) == {f"Bearer {KEY}"} and kept(store) == want


def test_the_key_is_in_no_output_when_the_judge_fails_or_the_key_cannot_be_a_header(binary, tmp_path, started):
    up, _ = served(tmp_path, started)
    for key in (KEY, KEY + "\nX-Injected: 1"):
        ran = hook(binary, tmp_path / "home", _url(up), "run", MCM_RUMINATE_JUDGE_URL="http://127.0.0.1:1/v1",
                   MCM_RUMINATE_JUDGE_MODEL="m", MCM_RUMINATE_JUDGE_KEY=key, MCM_RUMINATE_MAX_FAILURES="1")
        assert ran.returncode == 4 and KEY not in ran.stdout + ran.stderr and "X-Injected" not in ran.stdout + ran.stderr


def test_a_key_for_a_judge_on_the_network_over_plain_http_stops_before_anything_is_asked(binary, tmp_path, started):
    up, _ = served(tmp_path, started)
    proxy = started(Proxy(up.port))
    env = {"MCM_RUMINATE_JUDGE_URL": "http://192.168.77.20:4000/v1", "MCM_RUMINATE_JUDGE_MODEL": "m", "MCM_RUMINATE_JUDGE_KEY": KEY}
    for command in (["run"], ["run", "--judge", "hosted"], ["report", "--judge", "local"]):
        ran = hook(binary, tmp_path / "home", proxy.url, *command, **env)
        assert ran.returncode == 3 and KEY not in ran.stdout + ran.stderr, ran.stderr
        assert "https" in ran.stderr and "MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP=1" in ran.stderr
    assert proxy.seen == []


UP = ["http://", "https://", "HTTP://", "http:/", "[", "]", ":", ".", "localhost", "127.0.0.1", "::1", "::ffff:", "10.0.0.1",
      "8.8.8.8", "0x7f", "evil.com", ".local", ".lan", ".internal", ".home.arpa", "0", "1", "65535", "65536", "80", "/", "v1", "-", "_",
      "fe80::1", "fc00::", "a", "%", "@", "~", "0177", "169.254.1.1", "172.16.0.1", "172.32.0.1", "192.168.1.1", "2130706433",
      "LOCALHOST", "x", "//", "?", "#", " ", "\t", "\x1f", "\u00a0", "00", "+", "e", "f", "::", "1.2.3", "127.1", "0x", "0X7F", "\u0130", "\u212a", "\n"]
DP = ["evil.com", "EVIL.com", "ev\u0130l.com", "\u212a.com", ",", " ", "\x1f", "\u00a0", "localhost", "8.8.8.8", "x", "a", "\t", "[::1]", "::1",
      "65536", "\u2003", "\x85", "10.0.0.1", "LOCALHOST"]
RP = ["yes", "no", "YES", "No", "<think>", "</think>", " ", "\n", "\x1f", "\x85", "\u00a0", "\u200b", "\u00e9", "\u20ac", "1", ".", "/", "-",
      "\u017f", "\u212a", "\ufeff", "\x00", "\u2028", "\x1c", "y", "e", "s", "n", "o", "\t", "<THINK>", "\r", "\u3000", "\u180e", "\x0b", "\x0c",
      '{"answer":', '{"verdict": ', '"answer"', '"verdict"', '"yes"', '"no"', '"maybe"', "true", "false", "null", "}", "{", '"', ":", ",",
      '{"answer": "yes"}', '{"verdict": "NO"}', '{"answer": true}', '{"answer": "yes", "verdict": "no"}', "<think>x</think>", "NaN"]
BP = ["{", "}", "[", "]", '"choices"', '"message"', '"content"', ":", ",", '"YES"', '"no"', "null", "1", "NaN", "Infinity", "-Infinity", "true",
      " ", "\ufeff", '"\\ud800"', "1e999", '{"choices":[{"message":{"content":"YES"}}]}', '{"choices":[{"message":{"content":', '"x"', "0", '"0"',
      "\n", '"yes"', "}]}", "-", "01", '"\\u0000yes"', "'yes'", "/**/", '"content":"no"', "\xff", "\u00a0", "\t", "\r", "\x0c",
      '{"choices":[{"message":{"content":"{\\"answer\\": \\"yes\\"}"}}]}', '{"choices":[{"message":{"content":""}}]}',
      '{"model":"m1","choices":[{"message":{"content":"NO"}}]}', '"model"', '{"model":', '{"model":"\\u00e9x\\u0001","choices":[{"message":{"content":"YES"}}]}']
XP = ["{", "}", '"model"', '"messages"', '"stream"', '"Model"', '"a"', '"seed"', ":", ",", "1", "[", "]", "NaN", "null", "true", " ", '"x"',
      '{"a":1}', '{"a": {', "-1", "1.5", "1e5", '"\\u00e9"', "\n", "\u00a0", '"\\ud800"', "Infinity", "'", '"max_tokens"', '"STREAM"']
MP = ["m", "a", "\u00e9", "\x1f", " ", "/", "-", "x" * 70, "\u212a", "1", ":", "\x00", "\t", "q4_K_M"]
IPS = ["127.0.0.1", "::1", "10.0.0.7", "192.168.1.9", "172.16.5.5", "169.254.9.9", "fe80::9", "fd00::9", "8.8.8.8", "203.0.113.9",
       "2001:db8::9", "::ffff:10.0.0.7", "::ffff:8.8.8.8", "fe80::1%en0", "0.0.0.0", "junk", "", "127.0.0.2", "100.64.0.1"]
NP = ["0", "1", "9", ".", " ", "e", "-", "+", "\u0663", "_", "\t", "\x1f", "\u00a0", "1000000000", "00", "x", "\n"]
DEEP = ["[" * 200000, '{"choices":' + "[" * 200000,
        '{"choices":[{"message":{"content":"YES"}}],"x":' + "[" * 5000 + "]" * 5000 + "}",
        '{"choices":[{"message":{"content":"YES"}}],"x":' + '{"a":' * 20000 + "1" + "}" * 20000 + "}"]


def corpus(seed: int, count: int) -> dict:
    rng = random.Random(seed)

    def pick(parts, lo, hi):
        return "".join(rng.choice(parts) for _ in range(rng.randint(lo, hi)))
    settings = []
    while len(settings) < count:
        url = pick(UP, 1, 7) if rng.random() < .4 else rng.choice(["http://", "https://", "HTTP://"]) + pick(UP[3:], 1, 4)
        declared = pick(DP, 0, 4)
        if "\x00" in url + declared:
            continue
        try:
            host = rj._address(url.strip())[1]
        except rj.JudgeError:
            host = pick(["a", "localhost", "x.lan"], 1, 1)
        names = {host: rng.sample(IPS, rng.randint(0, 3))} if rng.random() < .8 else {}
        settings.append({"url": url, "declared": declared, "model": rng.choice(["m", " m ", "m m", "\x1fm", "m\u00a0", "a:b"]),
                         "mode": rng.choice(["local", "local", "hosted"]), "key": rng.random() < .5, "plain": rng.random() < .2,
                         "resolves": names})
    keys = ["model", "Model", "MESSAGES", "stream", "seed", "a", "", "max_tokens", "mode\u0130l"]
    values = ["1", '"x"', "[]", "{}", "null", "true", "1.5", '{"a": {"model": 1}}']
    shaped = ["{" + ", ".join(f'"{rng.choice(keys)}": {rng.choice(values)}' for _ in range(rng.randint(0, 3))) + "}" for _ in range(count)]
    extras = [pick(XP, 0, 9) for _ in range(count)] + shaped + ['{"a":' * 70 + "1" + "}" * 70, '{"a":' * 64 + "1" + "}" * 64] + ['{"a":' * 200000, "[" * 200000, '{"a":"' + "x" * 5000 + '"}', '{"a":1}' + " " * 5000]
    models = [{"body": pick(BP, 1, 10).encode("utf-8"), "values": [pick(MP, 0, 5) for _ in range(rng.randint(0, 2))]} for _ in range(count)]
    models += [{"body": json.dumps({"model": rng.choice([pick(MP, 0, 5), pick(MP, 0, 5), 7, None, ["a"]]),
                                    "choices": [{"message": {"content": "YES"}}]}).encode(),
                "values": [pick(MP, 0, 5) for _ in range(rng.randint(0, 2))]} for _ in range(count)]
    return {"settings": settings, "replies": [pick(RP, 0, 8) for _ in range(count)],
            "bodies": [pick(BP, 1, 10).encode("utf-8") for _ in range(count)] + [d.encode() for d in DEEP],
            "numbers": [pick(NP, 0, 6) for _ in range(count // 3)], "extras": extras, "models": models}


def python_reads(rows: dict, monkeypatch) -> dict:
    out = {"settings": [], "replies": [rj.reading(r) for r in rows["replies"]], "bodies": [],
           "numbers": [rj._amount(n, -1.0) for n in rows["numbers"]], "extras": [], "models": []}
    for row in rows["settings"]:
        names = row["resolves"]

        def resolve(host, port, names=names):
            if host not in names:
                raise socket.gaierror("no such host")
            return list(names[host])
        monkeypatch.setattr(rj, "_resolve", resolve)
        env = {"MCM_RUMINATE_JUDGE_URL": row["url"], "MCM_RUMINATE_JUDGE_MODEL": row["model"],
               "MCM_RUMINATE_JUDGE_LOCAL_HOSTS": row["declared"], "MCM_RUMINATE_JUDGE_KEY": "k" if row["key"] else "",
               "MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP": "1" if row["plain"] else ""}
        blank = {"ok": False, "why": "", "identity": "", "endpoint": "", "dial": None, "noted": False}
        try:
            p = rj.plan(row["mode"], env)
            out["settings"].append({"ok": True, "why": "", "identity": p["identity"], "endpoint": p["endpoint"], "dial": p["dial"],
                                    "noted": p["noted"]})
        except rj.Refused as e:
            out["settings"].append({**blank, "why": e.why})
        except rj.JudgeError:
            out["settings"].append({**blank, "why": "settings"})
    for body in rows["bodies"]:
        try:
            out["bodies"].append(rj.reading(rj._content(body)))
        except (ValueError, KeyError, IndexError, TypeError, RecursionError):
            out["bodies"].append("failed")
    for text in rows["extras"]:
        fields, why = rj.parse_extra(text)
        out["extras"].append({"why": why, "keys": sorted(fields)})
    for row in rows["models"]:
        try:
            said = rj.answered_by(rj._parse(row["body"])[1], row["values"])
        except (ValueError, KeyError, IndexError, TypeError, RecursionError):
            said = ""
        out["models"].append(said)
    return out


def go_reads(binary, home: Path, rows: dict) -> dict:
    home.mkdir(parents=True, exist_ok=True)
    sent = {**rows, "bodies": [base64.b64encode(b).decode() for b in rows["bodies"]],
            "models": [{"body": base64.b64encode(m["body"]).decode(), "values": m["values"]} for m in rows["models"]]}
    ran = subprocess.run([str(binary), "x-judge-table"], capture_output=True, text=True, encoding="utf-8", cwd=str(home),
                         input=json.dumps(sent), env=_scratch_env(home), timeout=300)
    assert ran.returncode == 0, ran.stderr[-2000:]
    got = json.loads(ran.stdout)
    for row in got["settings"]:
        if row["dial"] is None and row["ok"] is False:
            row["dial"] = None
    return got


def test_the_go_judge_and_the_python_judge_read_three_thousand_hostile_inputs_alike(binary, tmp_path, monkeypatch):
    rows = corpus(463, 1500)
    python, go = python_reads(rows, monkeypatch), go_reads(binary, tmp_path / "home", rows)
    differ = []
    for kind in ("settings", "replies", "bodies", "numbers", "extras", "models"):
        assert len(python[kind]) == len(go[kind]) == len(rows[kind])
        for given, p, g in zip(rows[kind], python[kind], go[kind]):
            if p != g:
                differ.append((kind, repr(given)[:160], p, g))
    assert not differ, f"{len(differ)} read differently, first: {differ[:8]}"
    # The corpus has to reach every answer, or agreeing on it shows little.
    assert {r["why"] for r in python["settings"]} >= {"", "settings", "not_local", "unresolved", "key_plain"}
    assert sum(r["ok"] for r in python["settings"]) > 100 and sum(1 for r in python["settings"] if r["dial"]) > 30
    assert set(python["replies"]) == {"yes", "no", "unclear", "failed"} and set(python["bodies"]) >= {"yes", "failed"}
    assert {r["why"] for r in python["extras"]} == {"", "not_json", "not_object", "reserved", "too_big", "too_deep"}
    assert sum(1 for r in python["extras"] if r["why"] == "" and r["keys"]) > 20 and sum(1 for m in python["models"] if m) > 20
    assert sum(1 for m in rows["models"] if m["values"]) > 100
    assert python["bodies"][-len(DEEP):] == ["failed"] * len(DEEP)
