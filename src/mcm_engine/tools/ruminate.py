"""The ruminate tools (#419): the store side of rumination, for a client that only asks the model."""
from __future__ import annotations

import json

from mcp.server.fastmcp import FastMCP

from .. import ruminate as corpus, ruminate_links as links, ruminate_steps as steps
from ..wiring import coerce_context


def _reply(fn) -> str:
    try:
        doc = fn()
    except steps.StepError as e:
        doc = {"error": e.code, "detail": str(e)}
    except links.LinkError as e:
        doc = {"error": "store", "detail": str(e)}
    return json.dumps(doc, ensure_ascii=False)


def register_ruminate_tools(mcp: FastMCP, ctx_or_db) -> None:
    """Register the ruminate tools. They take no tracker: a batch step is not a session step."""
    ctx = coerce_context(ctx_or_db)
    storage = ctx.storage

    @mcp.tool()
    def ruminate_survey(project: str = "") -> str:
        """How much of the store is untied: live entries with no relation, and problems with no answer. Read-only, JSON."""
        def doc() -> dict:
            out = corpus.survey(corpus.reads_of(storage), project=project)
            return {**out, "text": corpus.format_survey(out)}
        return _reply(doc)

    @mcp.tool()
    def ruminate_questions(judge: str, limit: int = 0, project: str = "", run_id: str = "") -> str:
        """The next pairs a model should be asked about, for a batch client. Read-only and counter-neutral. judge: local:MODEL or hosted:HOST:MODEL, the name answers are kept under. JSON: {"question_rev", "system", "questions": [{"source", "target", "user", "source_rev", "target_rev"}], "more"}. Send system and user to the model as they are; post each reply's first word with ruminate_answers. Pass the run_id ruminate_answers returned, so a pair this run got an unclear answer on is not sent again. A reply with "working" is a call that ran out of its slice of time: nothing was written; send the same call again."""
        return _reply(lambda: steps.questions(storage, judge, limit=limit, project=project, run_id=run_id))

    @mcp.tool()
    def ruminate_answers(judge: str, answers: list[dict], question_rev: str, run_id: str = "",
                         project: str = "") -> str:
        """Record a model's answers to ruminate_questions. Each answer: {"source", "target", "source_rev", "target_rev", "verdict": yes|no|unclear|failed}, copied from the question. A yes writes a fixes link marked as inferred; an answer whose entries changed is refused. Leave run_id empty on the first call and pass the one returned after that. project must be the one the questions were asked with. A reply with "working" is a call that ran out of its slice of time: nothing was written; send the same call again."""
        return _reply(lambda: steps.answers(storage, judge, answers, question_rev=question_rev, run_id=run_id,
                                            project=project))

    @mcp.tool()
    def ruminate_marks(judge: str = "none", run_id: str = "", limit: int = 0, project: str = "") -> str:
        """The no-model pass of rumination: entries that share enough file names and identifiers are linked as related, marked as inferred. With a model judge named, pairs still waiting for its answer are left alone. Run it after the answers, with the same run_id. A reply with "working" is a call that ran out of its slice of time: nothing was written; send the same call again."""
        return _reply(lambda: steps.marks(storage, judge, run_id=run_id, limit=limit, project=project))

    @mcp.tool()
    def ruminate_links(settle: bool = False) -> str:
        """How the inferred links have fared, by maker and by run: standing, stale (an end changed) or removed by someone. settle=True ends the stale ones first. JSON; "text" is the same for printing."""
        def doc() -> dict:
            n = links.settle(storage, corpus.reads_of(storage)) if settle else None
            out = links.audit(storage, corpus.reads_of(storage))
            text = links.format_audit(out)
            if n is None:
                return {**out, "text": text}
            return {**out, "settled": n, "text": f"Ended {n} stale link{'' if n == 1 else 's'}\n{text}"}
        return _reply(doc)

    @mcp.tool()
    def ruminate_undo(run_id: str) -> str:
        """Remove every link one rumination run wrote. JSON: {"run_id", "removed"}."""
        return _reply(lambda: steps.undo(storage, run_id))

    @mcp.tool()
    def ruminate_recall(pairs: int = 20) -> str:
        """For up to `pairs` inferred fixes links: does a search on the problem's own words show the note that fixes it, with links followed and without. Read-only and counter-neutral; each pair costs three searches. JSON."""
        most = max(1, min(pairs, steps.RECALL_MAX))
        def doc() -> dict:
            out = links.recall(ctx, most=most)
            return {**out, "text": links.format_recall(out)}
        return _reply(doc)

    @mcp.tool()
    def ruminate_report(judge: str = "none", project: str = "", limit: int = 0, days: int = 0, as_of: str = "",
                        answers: list[dict] = [], question_rev: str = "", final: bool = False) -> str:
        """Entries that may say the same thing, and entries nothing uses, for someone to act on. Read-only and counter-neutral; nothing is kept between calls. judge none: only what dedup calls a near-duplicate. With local:MODEL or hosted:HOST:MODEL the reply carries "system" and "questions": [{"a", "b", "user", "a_rev", "b_rev"}]; ask the model each one and call again with every answer so far, {"a", "b", "a_rev", "b_rev", "verdict": yes|no|unclear|failed}, and the question_rev, until no question comes back. limit bounds the questions; final=True asks no more. JSON; "text" is the report for printing. A reply with "working" is a call that ran out of its slice of time: nothing was written; send the same call again."""
        return _reply(lambda: steps.report(storage, judge, project=project, limit=limit, days=days, as_of=as_of,
                                           answers=answers, question_rev=question_rev, final=final))
