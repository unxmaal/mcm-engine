"""Candidate rules for "the agent followed a lesson", scored against two readers' labels (#336)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Callable, Iterable, Optional

from mcm_engine import jsonl

from . import hook_outcomes as ho

WINDOW = 5
RUN_WORDS = 5
RUN_CHARS = 24
FORM_CHARS = 4
ANSWERS = ("followed", "ignored", "not_applicable", "cannot_tell")
MIN_PREDICTED = 5
MIN_PRECISION = 0.8
WARNING_HEADS = ("NEGATIVE", "ERROR")
_LINE_RE = re.compile(r"^- (RULE|NEGATIVE|ERROR|KNOWLEDGE)(?:/[A-Z_]+)? #(\d+):? ?(.*)$")
_TAIL_RE = re.compile(r" \(get_entry\('[a-z]+', \d+\)\)$")
_SPAN_RE = re.compile(r"`([^`\n]+)`")
_HOLE_RE = re.compile(r"\s*(?:<[^>]*>|\.\.\.|…)")
_WORD_RE = re.compile(r"[A-Za-z0-9_./:=@+-]+")
_CODE_RE = re.compile(r"[A-Za-z0-9][_/=.-][A-Za-z0-9]")


def parse_line(line: str) -> Optional[dict]:
    """One entry line of a lesson message: its ref, its title and the fix text after it."""
    m = _LINE_RE.match(line.strip())
    if not m:
        return None
    title, _, fix = _TAIL_RE.sub("", m.group(3)).partition(" | Fix: ")
    return {"entry": f"{m.group(1).lower()}:{m.group(2)}", "title": title, "fix": fix,
            "warns": m.group(1) in WARNING_HEADS}


def _shown(call: dict) -> str:
    command = call["input"].get("command")
    return command if isinstance(command, str) else json.dumps(call["input"], sort_keys=True, ensure_ascii=False)


def _prompt(rec: dict) -> bool:
    if rec.get("type") != "user" or not ho._is_main(rec) or rec.get("isMeta"):
        return False
    return not any(b.get("type") == "tool_result" for b in ho._blocks(rec))


def windows(records: list[dict], session: str = "", *, window: int = WINDOW) -> list[dict]:
    """One window per entry a lesson message named: the hooked call and the agent's next calls and text."""
    calls, call_at, failed, result_at, texts = [], {}, {}, {}, []
    for pos, rec in enumerate(records):
        main = ho._is_main(rec)
        for b in ho._blocks(rec):
            kind = b.get("type")
            if kind == "tool_use" and b.get("id"):
                if b["id"] in call_at:
                    continue
                call_at[b["id"]] = {"id": b["id"], "name": str(b.get("name") or ""), "pos": pos, "main": main,
                                    "input": b.get("input") if isinstance(b.get("input"), dict) else {}}
                calls.append(call_at[b["id"]])
            elif kind == "tool_result" and b.get("tool_use_id") and b["tool_use_id"] not in failed:
                failed[b["tool_use_id"]], result_at[b["tool_use_id"]] = bool(b.get("is_error")), pos
            elif kind == "text" and main and rec.get("type") == "assistant" and isinstance(b.get("text"), str):
                texts.append((pos, b["text"]))
    out, seen = [], set()
    for pos, rec in enumerate(records):
        att = rec.get("attachment") if isinstance(rec.get("attachment"), dict) else None
        if not att or att.get("type") != "hook_additional_context":
            continue
        tid, content = str(att.get("toolUseID") or ""), att.get("content")
        hooked = call_at.get(tid)
        after = max(pos, result_at.get(tid, pos))
        later = [c for c in calls if c["pos"] > after and c["main"]][:window]
        end = later[-1]["pos"] if len(later) == window else next(
            (p for p in range(after + 1, len(records)) if _prompt(records[p])), len(records))
        for text in content if isinstance(content, list) else [content]:
            for message in ho.split_messages(text):
                if ho.kind_of(message) != "lessons":
                    continue
                for entry in filter(None, map(parse_line, message.split("\n")[1:])):
                    key = (tid if hooked else rec.get("uuid"), entry["entry"])
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append({"session": session, "tool_use_id": tid, **entry,
                                "tool": hooked["name"] if hooked else "", "hooked": _shown(hooked) if hooked else "",
                                "hooked_failed": failed.get(tid),
                                "calls": [{"name": c["name"], "text": _shown(c), "failed": failed.get(c["id"])}
                                          for c in later],
                                "said": [t for p, t in texts if after < p <= end]})
    return out


def transcripts(paths: Iterable) -> list[Path]:
    files = []
    for p in map(Path, paths):
        files.extend(sorted(p.glob("*.jsonl")) if p.is_dir() else [p])
    return files


def windows_of(files: Iterable[Path], *, window: int = WINDOW) -> list[dict]:
    """Windows of every transcript, a session's entry counted once however many files repeat it."""
    out, seen = [], set()
    for f in files:
        for w in windows(ho.load_records(f), f.stem, window=window):
            key = (w["session"], w["tool_use_id"], w["entry"])
            if key not in seen:
                seen.add(key)
                out.append(w)
    return out


def forms(text: str) -> list[str]:
    """What a lesson text names as code: each backticked run up to its first placeholder."""
    out = []
    for span in _SPAN_RE.findall(text):
        form = _HOLE_RE.split(span)[0].strip()
        if len(form) >= FORM_CHARS and form not in out:
            out.append(form)
    return out


def _fix_forms(fix: str) -> list[str]:
    out = forms(fix)
    for word in _WORD_RE.findall(_SPAN_RE.sub(" ", fix)):
        word = word.strip(".,;:")
        if len(word) >= FORM_CHARS and (word.startswith("--") or _CODE_RE.search(word)) and word not in out:
            out.append(word)
    return out


def _warned(w: dict) -> list[str]:
    return [f for f in forms(w["title"]) if f in w["hooked"]]


def _same_tool(w: dict) -> list[dict]:
    return [c for c in w["calls"] if c["name"] == w["tool"]]


def fix_applied(w: dict) -> bool:
    """The hooked call had a form the title warns of, and a later call of that tool has a form of the fix it lacked."""
    later = _same_tool(w)
    return bool(_warned(w)) and any(f not in w["hooked"] and any(f in c["text"] for c in later)
                                    for f in _fix_forms(w["fix"]))


def not_repeated(w: dict) -> bool:
    """The hooked call had a form the title warns of, and no later call of that tool in the window has it."""
    later = _same_tool(w)
    return bool(later) and any(all(f not in c["text"] for c in later) for f in _warned(w))


def failure_avoided(w: dict) -> bool:
    """A negative or error whose form the hooked call had: that call ran, and the next attempt ran without the form."""
    later = _same_tool(w)
    return (w["warns"] and bool(later) and w["hooked_failed"] is False
            and later[0]["failed"] is False and any(f not in later[0]["text"] for f in _warned(w)))


def cited(w: dict) -> bool:
    """The agent's own text names the entry by kind and id, or quotes a run of its title."""
    kind, num = w["entry"].split(":")
    ref = re.compile(rf"(?i)\b{kind}\s*#?{num}\b")
    words = w["title"].split()
    runs = [" ".join(words[i:i + RUN_WORDS]) for i in range(len(words) - RUN_WORDS + 1)]
    return any(ref.search(t) or any(len(r) >= RUN_CHARS and r in t for r in runs) for t in w["said"])


RULES: dict[str, Callable[[dict], bool]] = {
    "fix_applied": fix_applied, "not_repeated": not_repeated, "failure_avoided": failure_avoided, "cited": cited}


def predict(w: dict, rules: Optional[dict] = None) -> list[str]:
    return [name for name, rule in (RULES if rules is None else rules).items() if rule(w)]


def load_labels(path: Path) -> list[dict]:
    rows = []
    for line in jsonl.lines(Path(path).read_text(encoding="utf-8")):
        if not line.strip():
            continue
        row = json.loads(line)
        pair = row.get("labels")
        if not isinstance(pair, list) or len(pair) != 2 or any(a not in ANSWERS for a in pair):
            raise ValueError(f"labels must be two of {', '.join(ANSWERS)}: {line.strip()[:120]}")
        rows.append({"session": row["session"], "tool_use_id": row["tool_use_id"], "entry": row["entry"], "labels": pair})
    return rows


def _agreement(pairs: list[list[str]]) -> dict:
    n = len(pairs)
    if not n:
        return {"same": 0, "of": 0, "raw": None, "kappa": None}
    same = sum(1 for a, b in pairs if a == b)
    chance = sum(sum(1 for a, _ in pairs if a == k) * sum(1 for _, b in pairs if b == k) for k in ANSWERS) / (n * n)
    return {"same": same, "of": n, "raw": same / n, "kappa": (same / n - chance) / (1 - chance) if chance < 1 else None}


def score(found: list[dict], labels: list[dict], *, rules: Optional[dict] = None) -> dict:
    """Each rule, and any of them, against the windows both readers answered alike."""
    rules = RULES if rules is None else rules
    by = {(r["session"], r["tool_use_id"], r["entry"]): r["labels"] for r in labels}
    fired = {(w["session"], w["tool_use_id"], w["entry"]): predict(w, rules) for w in found}
    labelled = {k: pair for k, pair in by.items() if k in fired}
    agreed = {k: pair[0] for k, pair in labelled.items() if pair[0] == pair[1]}
    followed = sum(1 for a in agreed.values() if a == "followed")
    out = {}
    for name in [*rules, "any"]:
        hit = {k for k, names in fired.items() if (names if name == "any" else name in names)}
        predicted = [agreed[k] for k in hit if k in agreed]
        right = sum(1 for a in predicted if a == "followed")
        unfit = sum(1 for a in predicted if a == "not_applicable")
        precision = right / len(predicted) if predicted else None
        out[name] = {"fired": len(hit), "predicted": len(predicted), "right": right, "precision": precision,
                     "recall": right / followed if followed else None, "not_applicable": unfit,
                     "left_out": sum(1 for k in hit if k in labelled and k not in agreed),
                     "passes": len(predicted) >= MIN_PREDICTED and precision >= MIN_PRECISION and not unfit}
    return {"windows": len(fired), "labelled": len(labelled), "unmatched_labels": len(by) - len(labelled),
            "disagreed": len(labelled) - len(agreed), "scored": len(agreed), "followed": followed,
            "answers": {a: sum(1 for v in agreed.values() if v == a) for a in ANSWERS},
            "agreement": _agreement(list(labelled.values())), "rules": out,
            "bar": {"min_predicted": MIN_PREDICTED, "min_precision": MIN_PRECISION}}


def _share(n: int, of: int) -> str:
    return f"{n} of {of} ({n / of:.0%})" if of else "unavailable"


def format_report(rep: dict, files: Optional[int] = None) -> str:
    where = f" in {files} transcripts" if files is not None else ""
    out = [f"{rep['windows']} lesson windows{where}; {rep['labelled']} labelled by two readers"]
    if rep.get("unmatched_labels"):
        out.append(f"{rep['unmatched_labels']} labels name a window that is not in these transcripts")
    agree, labelled = rep["agreement"], bool(rep["labelled"])
    kappa = "unavailable" if agree["kappa"] is None else f"{agree['kappa']:.2f}"
    out.append(f"readers agree on {_share(agree['same'], agree['of'])}, kappa {kappa}; "
               f"{rep['disagreed']} left out of scoring")
    if labelled:
        out.append("both readers: " + ", ".join(f"{a} {n}" for a, n in rep["answers"].items()))
    out.append(f"{'rule':<16} {'fired':>5}  {'precision':<16} {'recall':<16} {'not_applicable':>14}  "
               f"{'left out':>8}  bar")
    for name, r in rep["rules"].items():
        out.append(f"{name:<16} {r['fired']:>5}  {_share(r['right'], r['predicted']):<16} "
                   f"{_share(r['right'], rep['followed']):<16} {r['not_applicable']:>14}  {r['left_out']:>8}  "
                   f"{'yes' if r['passes'] else 'no'}")
    bar = rep["bar"]
    out.append(f"bar: at least {bar['min_predicted']} predicted, precision at least {bar['min_precision']:.0%}, "
               "none on a window both readers called not_applicable")
    return "\n".join(out)
