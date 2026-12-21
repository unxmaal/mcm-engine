"""Rumination as a server takes it (#419): questions out, answers in, then the no-model pass."""
from __future__ import annotations

import hashlib
import re
import time
from typing import Iterable, Optional

from datetime import datetime, timezone

from . import ruminate, ruminate_judge as rj, ruminate_links as rl, ruminate_report as rr
from .tunables import env_int

VERSION = 1
QUESTIONS_BATCH = env_int("MCM_RUMINATE_QUESTIONS_BATCH", 20)
QUESTIONS_MAX = env_int("MCM_RUMINATE_QUESTIONS_MAX", 50)
QUESTIONS_BYTES = env_int("MCM_RUMINATE_QUESTIONS_BYTES", 65536)
RECALL_MAX = 200
REPORT_ANSWERS_MAX = 5000
SAID = ("yes", "no", "unclear", "failed")
JUDGE = re.compile(r"none|local:\S+|hosted:[^\s:]+:\S+")
RUN_ID = re.compile(r"rum-\d{8}T\d{6}Z-[0-9a-f]{8}")
_NAME = re.compile(r"([a-z]+)#(\d+)")
_KEPT: dict = {}
_SIGS: dict = {}
_MARKS: dict = {}
SIGNATURES_MAX = 20000
SLICE_MS = env_int("MCM_RUMINATE_SLICE_MS", 100)
RESTARTS = 3
_now = time.monotonic


class StepError(RuntimeError):
    """A call the server will not act on; code is what the client reads."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def _lists(entries, pace: Optional[ruminate.Slice] = None) -> dict:
    """The shortlists of these entries, built once for as long as no entry's text, kind or id changes, and a
    slice at a time when there is a pace. Lists started over RESTARTS times running are built in one go."""
    knobs = (ruminate.PER_ANCHOR, ruminate.RARE_STRONG, ruminate.RARE_STRONG_SHARE, ruminate.RARE_WORD,
             ruminate.RARE_WORD_SHARE, ruminate.MIN_WORDS, sorted(ruminate.WEIGHT.items()))
    key = hashlib.sha256("|".join([repr(knobs)] + [f"{e.kind}#{e.id}:{rj.revision(e)}" for e in entries])
                         .encode("utf-8")).hexdigest()
    if _KEPT.get("key") != key:
        again = _KEPT.get("again", 0) + 1 if "work" in _KEPT else 0
        _KEPT.clear()
        _KEPT.update(key=key, work=ruminate.shortlisting(entries, kept=_MARKS), again=again)
    while "lists" not in _KEPT:
        if pace is not None and _KEPT["again"] < RESTARTS and pace.over():
            raise ruminate.Later(*_KEPT.get("at", ("marks", 0, len(entries))))
        try:
            _KEPT["at"] = next(_KEPT["work"])
        except StopIteration as end:
            _KEPT.clear()
            _KEPT.update(key=key, lists=end.value)
            for old in list(_MARKS)[:max(0, len(_MARKS) - SIGNATURES_MAX)]:
                del _MARKS[old]
    return _KEPT["lists"]


def _paced() -> tuple:
    """This call's slice, and the shortlists as it paces them."""
    pace = ruminate.Slice(SLICE_MS, _now)
    return pace, lambda entries: _lists(entries, pace)


def _working(later: ruminate.Later, **reply) -> dict:
    return {"version": VERSION, **reply,
            "working": {"stage": later.stage, "done": later.done, "of": later.of},
            "text": f"Still working: {later.stage}, {later.done} of {later.of}. Send the same call again."}


def _judge(judge: str) -> str:
    if not isinstance(judge, str) or not JUDGE.fullmatch(judge):
        raise StepError("bad_judge", "judge is none, local:MODEL or hosted:HOST:MODEL")
    return judge


def claim(storage, run_id: str, judge: str) -> str:
    """A new run id, or the given one when it is this server's kind and no other judge's run."""
    if not run_id:
        return rl.new_run_id()
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise StepError("bad_run", "run_id is not one this server gave; leave it empty to start a run")
    if judge == "none":
        return run_id
    makers = {o.origin for o in storage.list_relation_origins(run_id=run_id)} - {f"ruminator:{rj.MARKS}"}
    judges = {v.judge.rsplit("#", 1)[0] for v in storage.list_verdicts() if v.run_id == run_id} \
        if rl._remembers(storage) else set()
    if makers - {f"ruminator:{judge}"} or judges - {judge}:
        raise StepError("bad_run", "that run belongs to another judge")
    return run_id


def questions(storage, judge: str, *, limit: int = 0, project: str = "", run_id: str = "") -> dict:
    """The next pairs this judge has not answered, as the model is to be sent them. Reads only. With a run
    named, a pair that run already got an unclear answer on is not sent again; with none, the reply names one."""
    judge = _judge(judge)
    skip = rl.settled(storage)
    seen = {}
    named, run_id = bool(run_id), claim(storage, run_id, judge)
    if named and judge != "none" and rl._remembers(storage):
        seen = {((v.source_type, v.source_id), (v.target_type, v.target_id)): (v.source_rev, v.target_rev)
                for v in storage.list_verdicts(judge=rl.memory_of(judge))
                if v.run_id == run_id and v.verdict == "unclear"}
    head = {"version": VERSION, "judge": judge, "run_id": run_id, "question_rev": rj.question_rev(),
            "system": rj.SYSTEM}
    if judge == "none":
        return {**head, "questions": [], "more": False, "remembered": 0}
    n = max(1, min(limit if limit and limit > 0 else QUESTIONS_BATCH, QUESTIONS_MAX))
    asker = rj.Collect(rl.remembered(storage, judge), n, QUESTIONS_BYTES, seen)
    try:
        rj.run(ruminate.reads_of(storage), None, judge, project=project, skip=skip, asker=asker,
               shortlists=_paced()[1])
    except ruminate.Later as later:
        return _working(later, **{k: v for k, v in head.items() if k != "version"}, questions=[], more=True,
                        remembered=0)
    return {**head, "questions": asker.questions, "more": asker.stopped == "batch", "remembered": asker.recalled}


def _posted(rows: Iterable) -> tuple:
    posted, bad = {}, 0
    for row in rows:
        names = [_NAME.fullmatch(str(row.get(k, ""))) for k in ("source", "target")] if isinstance(row, dict) else []
        if (not names or not all(names) or any(m.group(1) not in ruminate.KINDS for m in names)
                or row.get("verdict") not in SAID
                or not all(isinstance(row.get(k), str) for k in ("source_rev", "target_rev"))):
            bad += 1
            continue
        model = row.get("answered_by")
        if model is not None and not isinstance(model, str):
            bad += 1
            continue
        key = tuple((m.group(1), int(m.group(2))) for m in names)
        posted[key] = (row["verdict"], row["source_rev"], row["target_rev"], rj.clean_model(model))
    return posted, bad


def answers(storage, judge: str, rows: list, *, question_rev: str, run_id: str = "", project: str = "") -> dict:
    """Record what the model said: a yes becomes a fixes link, a yes or no is remembered. An answer whose
    entries changed since it was asked, or that was never open, is refused and counted."""
    judge = _judge(judge)
    if judge == "none":
        raise StepError("bad_judge", "none asks nothing, so it has no answers")
    if question_rev != rj.question_rev():
        raise StepError("question_changed", "the question's wording changed; fetch the questions again")
    if not isinstance(rows, list) or len(rows) > QUESTIONS_MAX:
        raise StepError("too_many", f"at most {QUESTIONS_MAX} answers a call")
    skip = rl.settled(storage)
    run_id = claim(storage, run_id, judge)
    posted, bad = _posted(rows)
    asker = rj.Replay(rl.remembered(storage, judge), posted)
    try:
        doc = rj.run(ruminate.reads_of(storage), None, judge, project=project, anchors={key[1] for key in posted},
                     skip=skip, asker=asker, shortlists=_paced()[1])
    except ruminate.Later as later:
        return _working(later, run_id=run_id, judge=judge, written=0, recorded=0, unclear=0, failed=0, refused={})
    doc["findings"] = [f for f in doc["findings"] if f["relation"] == "fixes"]
    out = rl.write(storage, doc, run_id)
    refused = {"changed": asker.changed, "not_pending": len(posted) - len(asker.used), "bad": bad,
               "exists": out["refused"]}
    text = (f"Run {run_id}, judge {judge}: {len(rows)} answers taken; {out['written']} fixes links written; "
            f"{out['recorded']} remembered; unclear {asker.unclear}; failed {asker.failed}; "
            f"refused {sum(refused.values())}")
    return {"version": VERSION, "run_id": run_id, "judge": judge, "written": out["written"],
            "recorded": out["recorded"], "unclear": asker.unclear, "failed": asker.failed,
            "refused": {k: v for k, v in refused.items() if v}, "text": text}


def marks(storage, judge: str = "none", *, run_id: str = "", limit: int = 0, project: str = "") -> dict:
    """The no-model pass: pairs that share enough file names and identifiers become related. With a model
    judge named, a pair that still waits for its answer is left alone."""
    judge = _judge(judge)
    skip = rl.settled(storage)
    run_id = claim(storage, run_id, judge)
    asker = rj._Asker(None) if judge == "none" else rj.Replay(rl.remembered(storage, judge), {})
    try:
        doc = rj.run(ruminate.reads_of(storage), None, judge, project=project,
                     limit=limit if limit and limit > 0 else None, skip=skip, asker=asker, shortlists=_paced()[1])
    except ruminate.Later as later:
        return _working(later, run_id=run_id, judge=judge, written=0, refused=0, waiting=0)
    doc["verdicts"] = []
    out = rl.write(storage, doc, run_id)
    text = (f"Run {run_id}: {out['written']} related links written from shared file names and identifiers; "
            f"{asker.waiting} pairs wait for the model")
    return {"version": VERSION, "run_id": run_id, "judge": judge, "written": out["written"],
            "refused": out["refused"], "entries": doc["entries"], "waiting": asker.waiting, "text": text}


def undo(storage, run_id: str) -> dict:
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise StepError("bad_run", "run_id is not one this server gave")
    n = rl.undo(storage, run_id)
    return {"run_id": run_id, "removed": n, "text": f"Run {run_id}: {n} links removed"}


def report(storage, judge: str = "none", *, project: str = "", limit: int = 0, days: int = 0, as_of: str = "",
           answers: Iterable = (), question_rev: str = "", final: bool = False) -> dict:
    """Duplicates and dead weight, for someone to act on. Writes nothing and keeps nothing: with a model judge
    the reply carries the next pairs to ask, and the client sends every answer it has with each call."""
    judge = _judge(judge)
    rows = list(answers) if isinstance(answers, (list, tuple)) else None
    if rows is None or len(rows) > REPORT_ANSWERS_MAX:
        raise StepError("too_many", f"at most {REPORT_ANSWERS_MAX} answers a call")
    if rows and judge == "none":
        raise StepError("bad_judge", "none asks nothing, so it has no answers")
    if rows and question_rev != rr.question_rev():
        raise StepError("question_changed", "the question's wording changed; ask for the report again")
    try:
        now = datetime.fromisoformat(as_of).replace(tzinfo=timezone.utc) if as_of else None
    except (TypeError, ValueError):
        raise StepError("bad_date", "as_of is a date, YYYY-MM-DD") from None
    asker = None
    if judge != "none":
        room = 0 if final else max(1, min(QUESTIONS_BATCH, QUESTIONS_MAX))
        asker = rr.Posted(rows, limit if limit and limit > 0 else None, room, QUESTIONS_BYTES, _SIGS)
    pace, lists = _paced()
    try:
        doc = rr.report(ruminate.reads_of(storage), None, judge, project=project,
                        days=days if days and days > 0 else None, now=now, asker=asker, shortlists=lists, sigs=_SIGS,
                        pace=pace)
    except ruminate.Later as later:
        return _working(later, judge=judge, question_rev=rr.question_rev(), system=rr.SAME, questions=[], more=True)
    # Signatures are most of a report's time (#440); the oldest go when there are too many.
    for key in list(_SIGS)[:max(0, len(_SIGS) - SIGNATURES_MAX)]:
        del _SIGS[key]
    return {"version": VERSION, **doc, "question_rev": rr.question_rev(), "system": rr.SAME,
            "questions": asker.questions if asker else [], "more": bool(asker and asker.more),
            **({"refused": asker.refused()} if asker and asker.refused() else {}), "text": rr.format_report(doc)}
