"""add_rule compares the new rule with the stored ones, not every stored pair (#505)."""
from __future__ import annotations

import random

import pytest

from mcm_engine import dedup
from mcm_engine.backends import RuleRow
from .test_conflict import _wire

WORDS = [f"w{i}" for i in range(400)]


def _text(rng, n):
    return " ".join(rng.choices(WORDS, k=n))


def _corpus(n, seed=505):
    """Random topics and bodies, with every seventh topic a near copy of an earlier one."""
    rng, items = random.Random(seed), []
    for i in range(1, n + 1):
        topic = _text(rng, 12)
        if i % 7 == 0:
            topic = " ".join(items[rng.randrange(len(items))][1].split()[:-1] + ["edited"])
        items.append((i, topic, _text(rng, 60)))
    items += [(n + 1, "", _text(rng, 60)), (n + 2, "", _text(rng, 60)), (n + 3, _text(rng, 12), "  ")]
    return items


def _every_pair(items, topic_threshold=dedup.TOPIC_THRESHOLD, min_entropy=dedup.MIN_ENTROPY):
    """The definition: every pair, both signatures."""
    rows = [r for r in items if dedup.shannon_entropy(r[1]) >= min_entropy and dedup._tokens(r[2])]
    topic = {r[0]: dedup.minhash_signature(r[1]) for r in rows}
    body = {r[0]: dedup.minhash_signature(r[2]) for r in rows}
    text = {r[0]: r[2] for r in rows}
    return sorted(
        (a, b, dedup.classify_conflict(text[a], text[b]))
        for a in text for b in text if a < b
        and dedup._signature_similarity(topic[a], topic[b]) >= topic_threshold
        and dedup._signature_similarity(body[a], body[b]) <= dedup.BODY_THRESHOLD)


@pytest.fixture
def signed(monkeypatch):
    texts = []
    real = dedup.minhash_signature
    monkeypatch.setattr(dedup, "minhash_signature", lambda t, *a: texts.append(t) or real(t, *a))
    return texts


@pytest.mark.parametrize("how", [{}, {"min_entropy": 0.0}, {"topic_threshold": 0.0}])
def test_the_pairs_are_the_ones_comparing_everything_finds(how):
    items = _corpus(120)
    want = _every_pair(items, **how)
    assert len(want) >= 10
    assert dedup.find_conflicts(items, **how) == want


@pytest.mark.parametrize("how", [{}, {"min_entropy": 0.0}, {"topic_threshold": 0.0}])
def test_asking_for_one_item_gives_exactly_its_pairs(how):
    items = _corpus(120)
    every = _every_pair(items, **how)
    for rid, _, _ in items:
        assert dedup.find_conflicts(items, only=rid, **how) == [p for p in every if rid in p[:2]], rid
    assert dedup.find_conflicts(items, only=9999, **how) == []


def test_only_topic_matches_have_their_bodies_fingerprinted(signed):
    items = _corpus(300)
    dedup.find_conflicts(items)
    bodies = {b for _, _, b in items}
    assert len([t for t in signed if t in bodies]) < 150


def test_a_new_rule_in_a_large_store_fingerprints_a_handful_and_still_names_the_conflict(tmp_path, signed):
    tools, storage = _wire(tmp_path)
    rng = random.Random(1)
    for i in range(3000):
        storage.insert_rule(RuleRow(id=0, title=f"rule {i} {_text(rng, 8)}", keywords=_text(rng, 6),
                                        content=_text(rng, 40)))
    storage.insert_rule(RuleRow(id=0, title="retry the numbat upload when the gateway drops it",
                                    keywords="numbat, upload, gateway", content="Always retry three times with a pause."))
    signed.clear()
    said = tools["add_rule"](
        title="retry the numbat upload when the gateway drops it now", keywords="numbat, upload, gateway",
        content="Never send it twice; file a ticket for the owner instead.")
    assert "may conflict with" in said and "numbat upload" in said
    assert len(signed) < 100, len(signed)
