"""#260: the server keeps the bytes of every tool response, by tool, with the
nudge counted apart from the answer, and a tool reads the figures back."""
from __future__ import annotations

import json

import pytest

from mcm_engine.config import MCMConfig
from mcm_engine.response_sizes import ResponseSizes
from mcm_engine.server import MCMServer
from mcm_engine.tracker import NUDGE_DIVIDER


def test_known_lengths_read_back_as_count_total_median_and_p90():
    sizes = ResponseSizes()
    for n in range(1, 11):
        sizes.record("search", "x" * (n * 10))
    sizes.record("get_entry", "y" * 7)
    rep = sizes.report()
    assert rep["tools"]["search"] == {
        "count": 10, "bytes": 550, "median": 50, "p90": 90, "max": 100, "nudge_bytes": 0}
    assert rep["tools"]["get_entry"] == {
        "count": 1, "bytes": 7, "median": 7, "p90": 7, "max": 7, "nudge_bytes": 0}
    assert rep["total"] == {"count": 11, "bytes": 557, "nudge_bytes": 0}
    assert list(rep["tools"]) == ["search", "get_entry"]  # largest total first


def test_the_nudge_is_counted_apart_from_the_answer():
    sizes = ResponseSizes()
    nudge = NUDGE_DIVIDER + "REMINDER: store your findings"
    sizes.record("search", "answer" + nudge)
    sizes.record("search", "a line\n\n---\nnot a nudge")
    t = sizes.report()["tools"]["search"]
    assert (t["count"], t["nudge_bytes"]) == (2, len(nudge))
    assert t["bytes"] == len("answer") + len("a line\n\n---\nnot a nudge")


def test_bytes_are_bytes_and_a_structured_result_is_its_json():
    sizes = ResponseSizes()
    sizes.record("a", "é")
    sizes.record("b", {"k": "v"})
    rep = sizes.report()["tools"]
    assert rep["a"]["bytes"] == 2
    assert rep["b"]["bytes"] == len(json.dumps({"k": "v"}))


def test_only_the_newest_values_are_kept_for_the_percentiles_but_totals_stay_exact():
    sizes = ResponseSizes(keep=4)
    for n in (1000, 1000, 1, 2, 3, 4):
        sizes.record("t", "x" * n)
    t = sizes.report()["tools"]["t"]
    assert (t["count"], t["bytes"], t["max"]) == (6, 2010, 1000)
    assert (t["median"], t["p90"]) == (2, 4)


@pytest.fixture
def server(tmp_path):
    return MCMServer(MCMConfig(project_name="t", db_path=str(tmp_path / "t.db")),
                     project_root=tmp_path)


def _fn(server, name):
    return server.mcp._tool_manager._tools[name].fn.__wrapped__


def test_every_tool_call_on_the_server_is_recorded(server):
    out = _fn(server, "add_knowledge")(topic="tile count", summary="there are 136")
    found = _fn(server, "search")(query="tile")
    rep = server.response_sizes.report()["tools"]
    assert rep["add_knowledge"]["count"] == 1 and rep["search"]["count"] == 1
    assert (rep["add_knowledge"]["bytes"] + rep["add_knowledge"]["nudge_bytes"]
            == len(out.encode()))
    assert rep["search"]["bytes"] + rep["search"]["nudge_bytes"] == len(found.encode())
    assert rep["search"]["bytes"] > 0


def test_a_tool_registered_later_is_recorded_too(server):
    @server.mcp.tool()
    def plugin_echo(text: str) -> str:
        """Echo."""
        return text

    assert _fn(server, "plugin_echo")(text="12345") == "12345"
    assert server.response_sizes.report()["tools"]["plugin_echo"]["bytes"] == 5
    # the wrapper keeps the signature the schema is built from
    schema = server.mcp._tool_manager._tools["plugin_echo"].parameters
    assert list(schema["properties"]) == ["text"]


def test_the_report_tool_reads_the_figures_back(server):
    for _ in range(3):
        _fn(server, "search")(query="nothing here")
    text = _fn(server, "response_sizes_report")()
    assert "search" in text and "count=3" in text
    as_json = json.loads(_fn(server, "response_sizes_report")(as_json=True))
    assert as_json["tools"]["search"]["count"] == 3
    assert as_json["tools"]["response_sizes_report"]["count"] == 1
    assert as_json["since"]


def test_a_tool_that_raises_is_not_counted(server):
    @server.mcp.tool()
    def boom() -> str:
        """Raise."""
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        _fn(server, "boom")()
    assert "boom" not in server.response_sizes.report()["tools"]
