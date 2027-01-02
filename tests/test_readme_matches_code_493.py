"""#493: the README is held to the code: commands, flags, tools, paths, links, versions, schema and style."""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
README = REPO / "README.md"
PROGRAMS = ("mcm-engine", "mcm-hook")
HOOK_MODIFIERS = {"prepared", "noscan", "plugin"}
FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")
VERSION = re.compile(r"(?<![\d.])\d+\.\d+\.\d+(?!\.?\d)")
# Identifiers in the README that look like tool names but are columns, events, options or plugin settings.
NOT_TOOLS = {"kb_rules", "link_use", "recall_log", "response_format"}
# Versions of other programs, not of this one.
OTHER_PROGRAMS_VERSIONS = {"1.18.29"}
BANNED = ("robust", "seamless", "leverage", "comprehensive", "powerful", "utilize", "delve", "holistic",
          "cutting-edge", "state-of-the-art", "game-changer", "supercharge", "empower", "unlock")
NON_ASCII_PUNCTUATION = "\u2014\u2013\u2265\u2264\u2192\u2260\u2026\u201c\u201d\u2019"


@dataclass
class Truth:
    engine_subs: dict[tuple, set]      # parser path -> its subcommand names
    engine_flags: dict[tuple, set]     # parser path -> its option strings
    hook_subs: set
    hook_flags: dict[tuple, set]       # ("ruminate", "run") -> flags
    tools: set
    top_level: set
    releases: set
    next_major: str
    schema: int
    notes: list = field(default_factory=list)


# ---------------------------------------------------------------- parsing

def split_markdown(text: str) -> tuple[list[tuple[str, str]], str]:
    """Fenced blocks as (info, body), and the rest of the text with fences taken out."""
    blocks: list[tuple[str, str]] = []
    prose: list[str] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        m = re.match(r"^\s*(`{3,})(.*)$", lines[i])
        if not m:
            prose.append(lines[i])
            i += 1
            continue
        fence, info = m.group(1), m.group(2).strip()
        body: list[str] = []
        i += 1
        while i < len(lines) and not re.match(rf"^\s*{fence}`*\s*$", lines[i]):
            body.append(lines[i])
            i += 1
        i += 1
        blocks.append((info, "\n".join(body)))
    return blocks, "\n".join(prose)


def inline_spans(prose: str) -> list[str]:
    return [" ".join(m.group(1).replace("\\|", "/").split()) for m in re.finditer(r"`([^`]+)`", prose)]


def command_lines(text: str) -> list[str]:
    out, pending = [], ""
    for raw in text.split("\n"):
        line = raw.rstrip()
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        out.append((pending + line).strip())
        pending = ""
    return out + ([pending.strip()] if pending.strip() else [])


def texts_with_code(readme: str) -> list[str]:
    """Every fenced line and inline span that can hold a command."""
    blocks, prose = split_markdown(readme)
    out = inline_spans(prose)
    for info, body in blocks:
        if info in ("", "sh", "bash", "shell"):
            out.extend(command_lines(body))
    return out


def occurrences(text: str):
    """Yield (program, tokens after it up to the end of that command)."""
    text = text.replace("\\|", "/")
    tokens = text.split()
    for i, tok in enumerate(tokens):
        if tok not in PROGRAMS:
            continue
        prev = tokens[i - 1] if i else ""
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if prev.startswith("-") or prev in ("exec", "run", "stop", "image:") or nxt == tok:
            continue
        rest: list[str] = []
        for t in tokens[i + 1:]:
            if t in ("|", "&&", ";", ">", "||") or t.startswith("#"):
                break
            if t in PROGRAMS:
                break
            rest.append(t)
        yield tok, rest


def plain_word(tok: str) -> bool:
    return re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", tok) is not None


def flags_of(tokens: list[str]) -> set[str]:
    return set(FLAG.findall(" ".join(tokens)))


# ---------------------------------------------------------------- the checks

def check_commands(readme: str, truth: Truth) -> list[str]:
    problems: list[str] = []
    for text in texts_with_code(readme):
        for program, rest in occurrences(text):
            if program == "mcm-engine":
                path: tuple = ()
                for tok in rest:
                    if tok.startswith("-"):
                        continue
                    subs = truth.engine_subs.get(path, set())
                    if tok in subs:
                        path += (tok,)
                    elif subs and plain_word(tok):
                        problems.append(f"mcm-engine {' '.join(path + (tok,))}: no such subcommand (in `{text}`)")
                        break
                    else:
                        break
                known = truth.engine_flags.get(path, set()) | {"--help"}
                for flag in sorted(flags_of(rest) - known):
                    problems.append(f"mcm-engine {' '.join(path)}: no flag {flag} (in `{text}`)")
            else:
                words = [t for t in rest if t not in HOOK_MODIFIERS]
                first = next((t for t in words if not t.startswith("-")), None)
                if first is None:
                    continue
                if first not in truth.hook_subs:
                    if plain_word(first):
                        problems.append(f"mcm-hook {first}: no such command (in `{text}`)")
                    continue
                path = (first,)
                if first == "ruminate":
                    after = words[words.index(first) + 1:]
                    sub = next((t for t in after if not t.startswith("-")), None)
                    if sub and plain_word(sub):
                        if ("ruminate", sub) not in truth.hook_flags:
                            problems.append(f"mcm-hook ruminate {sub}: no such command (in `{text}`)")
                            continue
                        path = ("ruminate", sub)
                    known = set().union(*(f for k, f in truth.hook_flags.items() if k[:len(path)] == path)) \
                        if any(k[:len(path)] == path for k in truth.hook_flags) else set()
                else:
                    known = truth.hook_flags.get(path, set())
                for flag in sorted(flags_of(words) - known - {"--help", "--json"} if path[0] == "ruminate" else
                                   flags_of(words) - known - {"--help"}):
                    problems.append(f"mcm-hook {' '.join(path)}: no flag {flag} (in `{text}`)")
    return problems


def check_every_command_is_named(readme: str, truth: Truth, exempt: set[str] = frozenset()) -> list[str]:
    blocks, prose = split_markdown(readme)
    seen = " ".join(inline_spans(prose) + [b for _, b in blocks]).replace("\\|", "/")
    seen = " ".join(seen.split())
    problems = []
    for path, subs in sorted(truth.engine_subs.items()):
        for sub in sorted(subs):
            words = " ".join(path + (sub,))
            if words in exempt:
                continue
            lead = "mcm-engine " if not path else ""
            if not re.search(rf"(?<![\w-]){lead}{re.escape(words)}(?![\w-])", seen):
                problems.append(f"mcm-engine {words} is not in the README")
    for sub in sorted(truth.hook_subs):
        if sub in exempt or sub.startswith("x-"):
            continue
        if not re.search(rf"(?<![\w-])mcm-hook (?:(?:prepared|noscan|plugin) )*{re.escape(sub)}(?![\w-])", seen):
            problems.append(f"mcm-hook {sub} is not in the README")
    return problems


def check_tools(readme: str, truth: Truth) -> list[str]:
    blocks, prose = split_markdown(readme)
    spans = inline_spans(prose)
    firsts = {t.split("_")[0] for t in truth.tools if "_" in t}
    problems = []
    for span in spans:
        for name in re.findall(r"(?<![\w.-])[a-z]+(?:_[a-z]+)+(?![\w.-])", span):
            if name.split("_")[0] in firsts and name not in truth.tools and name not in NOT_TOOLS:
                problems.append(f"{name}: not a tool the server registers")
    for m in re.finditer(r"\b(\d+) (?:tools|capabilities)\b", prose):
        if int(m.group(1)) != len(truth.tools):
            problems.append(f"README says {m.group(0)}, the server registers {len(truth.tools)}")
    named = set(re.findall(r"[a-z]+(?:_[a-z]+)*", " ".join(spans + [b for _, b in blocks])))
    for tool in sorted(truth.tools - named):
        problems.append(f"{tool}: registered but not in the README")
    return sorted(set(problems))


def slug(heading: str) -> str:
    h = heading.strip().replace("`", "").lower()
    h = re.sub(r"[^\w\- ]", "", h)
    return h.replace(" ", "-")


def check_links_and_paths(readme: str, truth: Truth, root: Path = REPO) -> list[str]:
    blocks, prose = split_markdown(readme)
    heads: dict[str, int] = {}
    anchors = set()
    for line in prose.split("\n"):
        m = re.match(r"^#{1,6}\s+(.*)$", line)
        if m:
            s = slug(m.group(1))
            n = heads.get(s, 0)
            heads[s] = n + 1
            anchors.add(s if n == 0 else f"{s}-{n}")
    problems = []
    for target in re.findall(r"\]\(([^)\s]+)\)", prose):
        if re.match(r"[a-z]+:", target):
            continue
        if target.startswith("#"):
            if target[1:] not in anchors:
                problems.append(f"{target}: no heading has that anchor")
            continue
        file, _, frag = target.partition("#")
        if not (root / file).exists():
            problems.append(f"{file}: no such path (link)")
    placeholder = re.compile(r"[*<>{}$]|\bNAME\b|\bDIR\b|\bFILE\b|\bID\b|\bX\b|\.\.\.")
    for span in inline_spans(prose):
        for tok in span.split():
            tok = tok.strip(",;:()[]")
            first = tok.split("/")[0]
            if "/" not in tok or first not in truth.top_level or placeholder.search(tok):
                continue
            if not (root / tok.rstrip("/")).exists():
                problems.append(f"{tok}: no such path")
    return sorted(set(problems))


def check_versions(readme: str, truth: Truth) -> list[str]:
    problems = []
    for v in sorted(set(VERSION.findall(readme))):
        if v in truth.releases or v == truth.next_major or v in OTHER_PROGRAMS_VERSIONS:
            continue
        problems.append(f"{v}: not a released version, the next major, or a known other program")
    for m in re.finditer(r"schema (?:version )?(\d+)\b", readme):
        if int(m.group(1)) > truth.schema:
            problems.append(f"schema {m.group(1)}: the code's schema is {truth.schema}")
    for m in re.finditer(r"current schema (?:version )?is (\d+)", readme):
        if int(m.group(1)) != truth.schema:
            problems.append(f"current schema {m.group(1)}: the code's schema is {truth.schema}")
    return problems


def check_style(readme: str) -> list[str]:
    problems = []
    for ch in NON_ASCII_PUNCTUATION:
        if ch in readme:
            problems.append(f"{ch!r} appears {readme.count(ch)} times")
    low = readme.lower()
    for word in BANNED:
        if re.search(rf"\b{re.escape(word)}\b", low):
            problems.append(f"banned word: {word}")
    blocks, prose = split_markdown(readme)
    for ip in set(re.findall(r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+(?:\.\d+)?\b", readme)):
        problems.append(f"an address from a private network: {ip}")
    for m in re.finditer(r"[a-z)`]!(?:\s|$)", re.sub(r"`[^`]*`", "", prose)):
        problems.append("an exclamation mark")
        break
    return problems


# ---------------------------------------------------------------- the truth, from the code

def _engine_truth():
    from mcm_engine import cli

    class Stop(Exception):
        pass

    caught = {}

    def grab(self, *a, **k):
        caught["parser"] = self
        raise Stop

    old = argparse.ArgumentParser.parse_args
    argparse.ArgumentParser.parse_args = grab
    argv = sys.argv
    sys.argv = ["mcm-engine", "status"]
    try:
        try:
            cli.main()
        except Stop:
            pass
    finally:
        argparse.ArgumentParser.parse_args = old
        sys.argv = argv
    subs: dict[tuple, set] = {}
    flags: dict[tuple, set] = {}

    def walk(parser, path=()):
        flags[path] = {s for a in parser._actions for s in a.option_strings}
        choices = {}
        for a in parser._actions:
            if isinstance(a, argparse._SubParsersAction):
                choices = a.choices
        subs[path] = set(choices)
        for name, child in choices.items():
            walk(child, path + (name,))

    walk(caught["parser"])
    return subs, flags


def _tools() -> set:
    from mcm_engine.config import MCMConfig
    from mcm_engine.server import MCMServer
    import tempfile

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        root = Path(d)
        server = MCMServer(MCMConfig(project_name="readme", db_path=str(root / "kb.db")), project_root=root)
        return {t.name for t in asyncio.run(server.mcp.list_tools())}


def _hook_truth(tmp: Path):
    go = shutil.which("go")
    if go is None:
        pytest.skip("no Go toolchain")
    out = tmp / ("mcm-hook.exe" if os.name == "nt" else "mcm-hook")
    p = subprocess.run([go, "build", "-o", str(out), "."], cwd=str(REPO / "hook"), capture_output=True, text=True,
                       env={**os.environ, "CGO_ENABLED": "0"})
    assert p.returncode == 0, p.stderr
    src = (REPO / "hook" / "main.go").read_text(encoding="utf-8")
    block = src.split("var commands = map[string]func([]byte) int{", 1)[1].split("\n}\n", 1)[0]
    typed = set(re.findall(r'^\tcase "([a-z-]+)":', src.split("switch asked = true; args[0] {", 1)[1].split("\n\t}\n", 1)[0], re.M))
    assert {"pair", "status"} <= typed
    subs = set(re.findall(r'"([a-z0-9-]+)":', block)) | {"mcp"} | typed
    flags: dict[tuple, set] = {}

    def help_of(*args) -> str:
        r = subprocess.run([str(out), *args, "--help"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return r.stdout + r.stderr

    for sub in sorted(typed - {"ruminate"}):
        flags[(sub,)] = set(FLAG.findall(help_of(sub)))
    for line in help_of("ruminate").split("\n"):
        m = re.search(r"mcm-hook ruminate (\w+)", line)
        if m:
            flags.setdefault(("ruminate", m.group(1)), set()).update(FLAG.findall(line))
    flags[("ruminate",)] = set().union(*(f for k, f in flags.items() if k[0] == "ruminate"))
    return subs, flags


def _releases() -> set:
    return set(re.findall(r"^## \[(\d+\.\d+\.\d+)\]", (REPO / "CHANGELOG.md").read_text(encoding="utf-8"), re.M))


def _top_level() -> set:
    return {p.name for p in REPO.iterdir() if not p.name.startswith(".") and p.name != "tmp"}


def _schema() -> int:
    return int(re.search(r"^CORE_VERSION = (\d+)", (REPO / "src/mcm_engine/schema.py").read_text(encoding="utf-8"), re.M).group(1))


@pytest.fixture(scope="module")
def truth(tmp_path_factory):
    subs, flags = _engine_truth()
    hook_subs, hook_flags = _hook_truth(tmp_path_factory.mktemp("hook"))
    releases = _releases()
    major = max(int(v.split(".")[0]) for v in releases)
    return Truth(subs, flags, hook_subs, hook_flags, _tools(), _top_level(), releases, f"{major + 1}.0.0", _schema())


@pytest.fixture(scope="module")
def readme():
    return README.read_text(encoding="utf-8")


# ---------------------------------------------------------------- fixtures: each check fires on a planted wrong name

def fake() -> Truth:
    return Truth(
        engine_subs={(): {"serve", "pair", "clients"}, ("clients",): {"list", "revoke"}, ("serve",): set(),
                      ("pair",): set(), ("clients", "list"): set(), ("clients", "revoke"): set()},
        engine_flags={(): {"--version"}, ("serve",): {"--port", "--host"}, ("pair",): {"--name"}, ("clients",): set(),
                      ("clients", "list"): {"--json"}, ("clients", "revoke"): {"--id"}},
        hook_subs={"pair", "status", "ruminate", "mcp"},
        hook_flags={("pair",): {"--replace"}, ("status",): {"--json"}, ("ruminate", "run"): {"--judge", "--limit"},
                    ("ruminate", "report"): {"--days"}, ("ruminate",): {"--judge", "--limit", "--days"}},
        tools={"search", "add_rule", "report_error", "find_duplicate_rules"},
        top_level={"src", "docs", "README.md"},
        releases={"5.4.0", "5.3.0"}, next_major="6.0.0", schema=31)


def test_a_wrong_engine_subcommand_or_flag_is_found_and_a_right_one_is_not():
    t = fake()
    assert check_commands("Run `mcm-engine pair --name laptop` then `mcm-engine clients revoke --id`.", t) == []
    bad = check_commands("Run `mcm-engine pairing` then `mcm-engine serve --prot 80`.", t)
    assert any("pairing" in p for p in bad) and any("--prot" in p for p in bad)
    assert check_commands("```sh\ndocker compose exec -T mcm-engine mcm-engine pair --name x | mcm-hook pair\n```", t) == []
    assert any("--nme" in p for p in check_commands("```sh\ndocker exec C mcm-engine pair \\\n  --nme x\n```", t))


def test_a_wrong_hook_command_or_flag_is_found_and_a_right_one_is_not():
    t = fake()
    assert check_commands("`mcm-hook ruminate run [--judge local\\|hosted] [--limit N]`, `mcm-hook prepared pair`", t) == []
    bad = check_commands("`mcm-hook unpair` and `mcm-hook ruminate run --jduge x` and `mcm-hook pair --force`", t)
    assert any("unpair" in p for p in bad) and any("--jduge" in p for p in bad) and any("--force" in p for p in bad)
    assert check_commands("`mcm-hook mcp`, `mcm-hook status --json`, `mcm-hook/server.json`, `mcm-engine.yaml`", t) == []


def test_a_command_missing_from_the_readme_is_found_and_a_named_one_is_not():
    t = fake()
    full = "`mcm-engine serve` `mcm-engine pair` `mcm-engine clients list` `mcm-engine clients revoke` `mcm-hook pair` " \
           "`mcm-hook status` `mcm-hook ruminate` `mcm-hook mcp` `clients`"
    assert check_every_command_is_named(full, t) == []
    gone = check_every_command_is_named(full.replace("`mcm-engine pair` ", "").replace("`mcm-hook status` ", ""), t)
    assert any("pair" in p and "mcm-engine" in p for p in gone) and any("status" in p for p in gone)


def test_a_tool_that_is_not_registered_is_found_and_a_registered_one_is_not():
    t = fake()
    ok = "`search(query)` `add_rule` `report_error` `find_duplicate_rules` and 4 tools."
    assert check_tools(ok, t) == []
    bad = check_tools(ok.replace("find_duplicate_rules", "find_duplicate_rule").replace("4 tools", "5 tools"), t)
    assert any("find_duplicate_rule:" in p for p in bad) and any("5 tools" in p for p in bad)
    assert any("find_duplicate_rules: registered" in p for p in bad)
    assert check_tools(ok + " `valid_until` `kb_rules`", t) == []


def test_a_broken_link_path_or_anchor_is_found_and_a_good_one_is_not(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("x", encoding="utf-8")
    t = fake()
    good = "## Make it `work`\n\nSee [it](#make-it-work), [a](docs/a.md) and `docs/a.md`, `docs/*.md`, `docs/NAME.md`.\n"
    assert check_links_and_paths(good, t, tmp_path) == []
    bad = check_links_and_paths(good + "[x](#make-it-wrk) [y](docs/b.md) `docs/c.md`\n", t, tmp_path)
    assert len(bad) == 3
    assert check_links_and_paths("```\n## not a heading\n```\n[x](#not-a-heading)\n", t, tmp_path) == ["#not-a-heading: no heading has that anchor"]


def test_a_wrong_version_or_schema_is_found_and_a_right_one_is_not():
    t = fake()
    assert check_versions("5.4.0, 6.0.0, 127.0.0.1, 1.18.29, schema 31, the current schema is 31.", t) == []
    bad = check_versions("5.9.0, schema 40, the current schema is 30.", t)
    assert len(bad) == 3


def test_style_is_found_where_it_breaks_and_not_where_it_holds():
    assert check_style("Short plain words. Use `a !b` here. Host kb.example.org.") == []
    bad = check_style("A robust tool \u2014 it works! Try 192.168.8.88.")
    assert len(bad) == 4


# ---------------------------------------------------------------- the real README

def test_every_command_and_flag_the_readme_names_exists(readme, truth):
    assert check_commands(readme, truth) == []


def test_every_command_the_code_has_is_in_the_readme(readme, truth):
    assert check_every_command_is_named(readme, truth) == []


def test_every_tool_the_readme_names_exists_and_every_tool_is_named(readme, truth):
    assert check_tools(readme, truth) == []


def test_every_path_and_link_in_the_readme_resolves(readme, truth):
    assert check_links_and_paths(readme, truth) == []


def test_every_version_and_schema_number_in_the_readme_is_the_code_s(readme, truth):
    assert check_versions(readme, truth) == []


def test_the_readme_keeps_the_house_style(readme):
    assert check_style(readme) == []
