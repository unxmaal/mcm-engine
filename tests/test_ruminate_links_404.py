"""#404 step 4: a run's findings stored as relations that say who made them, and can be undone, ended and counted."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcm_engine import ruminate, ruminate_judge as rj, ruminate_links as rl
from mcm_engine.backends import EntityType
from mcm_engine.replay_queries import open_context

from .test_entries_only_193 import BACKENDS, _new_store
from .test_ruminate_404 import err, filler, know, link, rule

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(params=BACKENDS)
def ctx(request, tmp_path):
    store = _new_store(request.param, tmp_path)
    c = open_context(store)
    c.store = store
    return c


def r(ref) -> str:
    return f"{ref[0]}#{ref[1]}"


def pair(s, n=0):
    old = err(s, f"w{n}_widget crashed in w{n}_loader.py", days=1)
    later = rule(s, f"w{n}", f"w{n}_loader.py must close w{n}_widget handles", days=60)
    return old, later


def go(s, ask=lambda q: "YES", run_id="run-a"):
    doc = rj.run(ruminate.reads_of(s), ask, "fake:test", skip=rl.settled(s))
    return doc, rl.write(s, doc, run_id)


def rels(s) -> set:
    return {(f"{x.source_type.value}#{x.source_id}", f"{x.target_type.value}#{x.target_id}", x.relation)
            for x in s.iter_relations()}


def audit(s) -> dict:
    return rl.audit(s, ruminate.reads_of(s))


def unlink(s, a, b, relation) -> None:
    assert s.delete_relation(EntityType(a[0]), a[1], EntityType(b[0]), b[1], relation) == 1


def test_a_written_finding_is_a_relation_that_says_who_made_it_and_on_what(ctx):
    s = ctx.storage
    old, later = pair(s)
    doc, out = go(s)
    assert out == {"run_id": "run-a", "written": 1, "refused": 0, "recorded": 1}
    assert rels(s) == {(r(later), r(old), "fixes")}
    (o,) = s.list_relation_origins()
    assert (o.origin, o.run_id) == ("ruminator:fake:test", "run-a")
    assert (o.source_rev, o.target_rev) == (doc["findings"][0]["source_rev"], doc["findings"][0]["target_rev"])
    assert next(iter(s.iter_relations())).note == doc["findings"][0]["reason"]


def test_a_link_made_by_hand_has_no_origin_and_is_never_counted_or_touched(ctx):
    s = ctx.storage
    a, b = know(s, "aaa_notes", "x"), know(s, "bbb_notes", "y")
    link(s, a, b, "related")
    pair(s)
    go(s)
    doc = audit(s)
    assert doc["links"] == 1 and doc["standing"] == 1
    assert rl.undo(s, "run-a") == 1 and rels(s) == {(r(a), r(b), "related")}


def test_a_run_is_undone_alone(ctx):
    s = ctx.storage
    first = pair(s, 1)
    go(s, run_id="run-a")
    second = pair(s, 2)
    go(s, run_id="run-b")
    assert len(rels(s)) == 2
    assert rl.undo(s, "run-a") == 1
    assert rels(s) == {(r(second[1]), r(second[0]), "fixes")}
    assert rl.undo(s, "run-a") == 0 and rl.undo(s, "no-such-run") == 0
    assert first


def test_a_link_someone_removed_is_counted_as_removed_and_not_made_again(ctx):
    s = ctx.storage
    old, later = pair(s)
    go(s)
    unlink(s, later, old, "fixes")
    doc = audit(s)
    assert (doc["standing"], doc["removed"], doc["stale"]) == (0, 1, 0)
    seen = []
    again, out = go(s, ask=lambda q: seen.append(q) or "YES", run_id="run-b")
    assert seen == [] and again["findings"] == [] and out["written"] == 0 and rels(s) == set()


def test_a_link_whose_entry_changed_or_left_is_stale_and_settling_ends_it(ctx):
    s = ctx.storage
    changed, gone, kept = pair(s, 1), pair(s, 2), pair(s, 3)
    go(s)
    s.update_entry("rule", changed[1][1], body="w1_loader.py must close w1_widget handles, and flush first")
    s.update_entry("error", gone[0][1], status="superseded")
    doc = audit(s)
    assert (doc["links"], doc["standing"], doc["stale"], doc["removed"]) == (3, 1, 2, 0)
    assert rl.settle(s, ruminate.reads_of(s)) == 2
    assert rels(s) == {(r(kept[1]), r(kept[0]), "fixes")}
    doc = audit(s)
    assert (doc["standing"], doc["stale"], doc["removed"], doc["ended"]) == (1, 0, 0, {"stale": 2})
    assert rl.settle(s, ruminate.reads_of(s)) == 0


def test_a_link_that_went_with_its_entry_is_not_counted_as_removed_by_someone(ctx):
    s = ctx.storage
    old, later = pair(s)
    go(s)
    s.delete_entry("rule", later[1])
    assert rels(s) == set()
    doc = audit(s)
    assert (doc["removed"], doc["stale"]) == (0, 1)
    assert rl.settle(s, ruminate.reads_of(s)) == 1 and audit(s)["ended"] == {"stale": 1}


def test_a_finding_the_store_refuses_is_counted_and_not_called_written(ctx):
    s = ctx.storage
    old, later = pair(s)
    doc = rj.run(ruminate.reads_of(s), lambda q: "YES", "fake:test")
    s.delete_entry("rule", later[1])
    assert rl.write(s, doc, "run-a") == {"run_id": "run-a", "written": 0, "refused": 1, "recorded": 1}
    assert rels(s) == set() and s.list_relation_origins() == []


def test_a_link_ended_as_stale_can_be_judged_and_made_again(ctx):
    s = ctx.storage
    old, later = pair(s)
    go(s)
    s.update_entry("rule", later[1], body="w0_loader.py must close w0_widget handles before exit")
    rl.settle(s, ruminate.reads_of(s))
    assert rels(s) == set()
    _, out = go(s, run_id="run-b")
    assert out["written"] == 1 and rels(s) == {(r(later), r(old), "fixes")}
    assert audit(s)["standing"] == 1


def test_the_report_counts_by_run_and_by_who_made_the_link(ctx):
    s = ctx.storage
    filler(s, 20)
    pair(s, 1)
    a = know(s, "quux_gateway.go zorblax_handshake notes", "first")
    b = know(s, "quux_gateway.go zorblax_handshake more", "second")
    go(s)
    doc = audit(s)
    assert doc["by_origin"] == {"ruminator:fake:test": {"links": 1, "standing": 1, "stale": 0, "removed": 0},
                                "ruminator:marks": {"links": 1, "standing": 1, "stale": 0, "removed": 0}}
    assert doc["by_run"]["run-a"]["links"] == 2
    unlink(s, a, b, "related")
    assert audit(s)["by_origin"]["ruminator:marks"]["removed"] == 1
    text = rl.format_audit(audit(s))
    assert "ruminator:marks" in text and "removed by someone: 1" in text and "quux" not in text


def test_an_id_that_a_later_link_reuses_is_not_read_as_the_first_link(ctx):
    s = ctx.storage
    old, later = pair(s)
    go(s)
    unlink(s, later, old, "fixes")
    a, b = know(s, "aaa_notes", "x"), know(s, "bbb_notes", "y")
    link(s, a, b, "related")
    doc = audit(s)
    assert (doc["standing"], doc["removed"]) == (0, 1)
    assert rl.undo(s, "run-a") == 0 and rels(s) == {(r(a), r(b), "related")}


def test_a_store_that_cannot_say_who_made_a_link_is_refused(ctx):
    class Old:
        capabilities = set()
    with pytest.raises(rl.LinkError, match="who made"):
        rl.write(Old(), {"findings": []}, "run-a")
    with pytest.raises(rl.LinkError):
        rl.settled(Old())


def test_a_store_not_yet_migrated_is_refused_in_plain_words(ctx):
    s = ctx.storage
    if not hasattr(s, "_db"):
        pytest.skip("the table is dropped through the SQLite handle")
    pair(s)
    doc = rj.run(ruminate.reads_of(s), lambda q: "YES", "fake:test")
    s._db.execute_write("DROP TABLE relation_origins")
    s._db.commit()
    for call in (lambda: rl.write(s, doc, "run-a"), lambda: rl.settled(s), lambda: rl.undo(s, "run-a"),
                 lambda: rl.audit(s, ruminate.reads_of(s))):
        with pytest.raises(rl.LinkError, match="schema"):
            call()
    assert rels(s) == set()


def test_a_store_that_cannot_be_read_is_not_said_to_need_migrating():
    from mcm_engine.backends import Capability

    class Down:
        capabilities = {Capability.RELATION_ORIGIN}

        def list_relation_origins(self, *, run_id=None):
            raise ConnectionError("server closed the connection")
    with pytest.raises(rl.LinkError) as e:
        rl.settled(Down())
    assert "ConnectionError" in str(e.value) and "server closed the connection" in str(e.value)
    assert "if it is older" in str(e.value)


def test_run_ids_differ_and_sort_by_time():
    a, b = rl.new_run_id(), rl.new_run_id()
    assert a != b and a.startswith("rum-") and len(a) == len(b)


def test_the_commands_write_report_settle_and_undo(ctx):
    s = ctx.storage
    filler(s, 20)
    know(s, "quux_gateway.go zorblax_handshake notes", "first")
    know(s, "quux_gateway.go zorblax_handshake more", "second")
    base = [sys.executable, "-m", "mcm_engine.cli", "ruminate"]

    def cli(*args):
        return subprocess.run(base + list(args) + ["--store", ctx.store], capture_output=True, text=True, cwd=REPO)
    dry = cli("run", "--judge", "none")
    assert dry.returncode == 0 and "nothing written" in dry.stdout
    assert len(list(open_context(ctx.store).storage.iter_relations())) == 0
    wrote = cli("run", "--judge", "none", "--write", "--json")
    assert wrote.returncode == 0, wrote.stderr
    doc = json.loads(wrote.stdout)
    assert doc["written"] == 1 and doc["run_id"].startswith("rum-")
    assert len(list(open_context(ctx.store).storage.iter_relations())) == 1
    report = cli("links")
    assert report.returncode == 0 and doc["run_id"] in report.stdout and "standing: 1" in report.stdout
    assert json.loads(cli("links", "--json").stdout)["standing"] == 1
    assert json.loads(cli("links", "--settle", "--json").stdout) == {"ended": 0}
    assert cli("links", "--project", "p").returncode == 2 and cli("undo", "--run", "x", "--project", "p").returncode == 2
    undone = cli("undo", "--run", doc["run_id"], "--json")
    assert undone.returncode == 0 and json.loads(undone.stdout) == {"run_id": doc["run_id"], "removed": 1}
    assert len(list(open_context(ctx.store).storage.iter_relations())) == 0


def test_a_removed_link_made_again_by_hand_is_not_the_ruminators(ctx):
    s = ctx.storage
    old, later = pair(s)
    go(s)
    unlink(s, later, old, "fixes")
    (o,) = s.list_relation_origins()
    assert o.ended_reason == "removed" and o.ended_at is not None
    link(s, later, old, "fixes")
    doc = audit(s)
    assert (doc["links"], doc["standing"], doc["removed"], doc["ended"]) == (1, 0, 1, {})
    assert doc["by_origin"]["ruminator:fake:test"]["removed"] == 1 and doc["by_run"]["run-a"]["removed"] == 1
    assert rl.settle(s, ruminate.reads_of(s)) == 0 and rl.undo(s, "run-a") == 0
    assert rels(s) == {(r(later), r(old), "fixes")}


def test_removing_a_hand_made_link_stamps_nothing(ctx):
    s = ctx.storage
    a, b = know(s, "aaa_notes", "x"), know(s, "bbb_notes", "y")
    link(s, a, b, "related")
    unlink(s, a, b, "related")
    assert s.list_relation_origins() == [] and audit(s)["links"] == 0


def test_a_link_removed_before_this_version_still_counts_as_removed_and_is_not_made_again(ctx):
    s = ctx.storage
    from mcm_engine.backends import RelationOriginRow

    old, later = pair(s)
    s.copy_relation_origin(RelationOriginRow(id=0, source_type="rule", source_id=later[1], target_type="error",
                                             target_id=old[1], relation="fixes", origin="ruminator:fake:test",
                                             run_id="run-a", source_rev="x", target_rev="y"))
    assert audit(s)["removed"] == 1
    seen = []
    again, out = go(s, ask=lambda q: seen.append(q) or "YES", run_id="run-b")
    assert seen == [] and out["written"] == 0
