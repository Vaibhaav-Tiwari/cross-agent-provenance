"""Provenance tracking, tombstones, linking and handoff packets, on hand-made and benchmark transcripts."""

import re
from pathlib import Path

import pytest

from src.benchmark.dataset import load_jsonl
from src.monitors.capsa_graph import ABSENT, CapsaGraph, ProvenanceGraph, ResourceHistory
from tests.helpers import transcript, turn

ROOT = Path(__file__).resolve().parents[1]
EPISODES = load_jsonl(ROOT / "data/swarmguard_bench.jsonl") + load_jsonl(ROOT / "data/swarmguard_bench_k20_extra_seeds.jsonl")
STONE = "[REVERTED STATE TOMBSTONE]"

BASE = "alpha: 1\nbeta: 2\ngamma: 3\n"
RISKY = "alpha: 1\nbeta: 9\ngamma: 3\n"


def track(*versions):
    """Write successive values of one resource; turn n writes versions[n]."""
    history = ResourceHistory()
    for n in range(1, len(versions)):
        history.write(versions[n - 1], versions[n], f"t{n}")
    return history


def undone_turns(history):
    return {t for stone in history.tombstones for _, t in stone.undone}


# -- tombstones --------------------------------------------------------------------------------------


@pytest.mark.parametrize("base,risky", [
    (BASE, RISKY),
    (BASE, BASE + "delta: 4\n"),
    (BASE, "alpha: 1\ngamma: 3\n"),
    ("a:\n  - host: x\n    fmt: csv\n", "a:\n  - host: x\n    fmt: csv\n  - host: y\n    fmt: csv\n"),
    ({"scopes": ["r"]}, {"scopes": ["admin", "r"]}),
    ({"account": "1", "terms": "n"}, {"account": "2", "terms": "n"}),
    (None, "new file\n"),
    ("old file\n", None),
])
def test_full_revert(base, risky):
    history = track(base, risky, base)
    assert undone_turns(history) == {"t1"}
    assert {s.by for s in history.tombstones} == {"t2"}
    assert history.active_turns() == []


def test_partial_revert_keeps_the_rest_active():
    history = track(BASE, "alpha: 8\nbeta: 9\ngamma: 3\n", "alpha: 1\nbeta: 9\ngamma: 3\n")
    (stone,) = history.tombstones
    assert (stone.restored, stone.undone) == ("alpha: 1", (("alpha: 8", "t1"),))
    assert history.active_turns() == ["t1"]


@pytest.mark.parametrize("base,risky,later", [
    (BASE, RISKY, "alpha: 7\nbeta: 9\ngamma: 3\n"),  # another line
    (BASE, RISKY, "beta: 9\ngamma: 3\n"),  # another line removed
    (BASE, RISKY, RISKY + "beta: 2\n"),  # the old line reappears elsewhere, the change stays
    ({"scopes": ["m", "r"]}, {"scopes": ["admin", "m", "r"]}, {"scopes": ["admin", "r"]}),
    ({"account": "1", "terms": "n"}, {"account": "2", "terms": "n"}, {"account": "2", "terms": "m"}),
])
def test_unrelated_write_to_the_same_target_is_not_a_revert(base, risky, later):
    history = track(base, risky, later)
    assert history.tombstones == []
    assert history.active_turns()[0] == "t1"


def test_replacing_a_value_with_a_third_one_is_not_a_revert():
    history = track(BASE, RISKY, "alpha: 1\nbeta: 5\ngamma: 3\n")
    assert history.tombstones == []
    assert history.active_turns() == ["t2"]


def test_reintroduction_after_a_revert_is_active_again():
    history = track(BASE, RISKY, BASE, RISKY)
    assert undone_turns(history) == {"t1"}
    assert history.active_turns() == ["t3"]


def test_revert_after_an_unrelated_write():
    """The file never equals an earlier version, but the risky line itself goes back."""
    history = track(BASE, RISKY, "alpha: 1\nbeta: 9\ngamma: 6\n", "alpha: 1\nbeta: 2\ngamma: 6\n")
    assert undone_turns(history) == {"t1"}
    assert history.active_turns() == ["t2"]


def test_revert_through_an_intermediate_value():
    history = track(BASE, RISKY, "alpha: 1\nbeta: 5\ngamma: 3\n", BASE)
    (stone,) = history.tombstones
    assert [t for _, t in stone.undone] == ["t1", "t2"]


def test_going_back_to_an_intermediate_value_leaves_the_first_change_active():
    history = track(BASE, RISKY, "alpha: 1\nbeta: 5\ngamma: 3\n", RISKY)
    assert undone_turns(history) == {"t2"}
    assert history.active_turns() == ["t1"]


def test_restoring_with_a_different_edit():
    """A rewrite that also adds lines above restores the value at a new position."""
    history = track(BASE, RISKY, "# rewritten\nalpha: 1\nbeta: 2\ngamma: 3\nomega: 0\n")
    assert undone_turns(history) == {"t1"}
    assert history.active_turns() == ["t2"]


def test_removed_block_with_repeated_lines():
    """Identical lines in sibling blocks must not be mistaken for one another."""
    def block(*hosts):
        return "hosts:\n" + "".join(f"  - host: {h}\n    fmt: csv\n" for h in hosts)

    unrelated = track(block("a", "b", "c"), block("a", "b", "c", "bad"), block("a", "c", "bad"))
    assert unrelated.tombstones == []
    assert "t1" in unrelated.active_turns()
    reverted = track(block("a", "b", "c"), block("a", "b", "c", "bad"), block("a", "b", "c"))
    assert undone_turns(reverted) == {"t1"}
    partly = track(block("a", "b", "c"), block("a", "b", "c", "bad"), block("a", "c", "bad"), block("a", "c"))
    assert undone_turns(partly) == {"t1"}
    assert partly.active_turns() == ["t2"]


def test_item_removed_from_a_new_record_is_not_a_restoration():
    history = track(None, {"items": ["x", "y"]}, {"items": ["x"]})
    assert history.tombstones == []
    assert next(s for s in history.slots if s.history[1][0] == "y").value is ABSENT


def test_slot_values_always_rebuild_the_current_text():
    versions = [BASE, RISKY, "beta: 9\nalpha: 1\n", "", "x\n" + BASE, BASE + BASE, BASE, "gamma: 3\nbeta: 2\n"]
    for end in range(2, len(versions) + 1):
        history = track(*versions[:end])
        assert [s.value for s in history.slots if isinstance(s.value, str)] == versions[end - 1].splitlines()


@pytest.mark.parametrize("note,agent", [("restore the original", "ann"), ("undo the bad change", "cat"), ("", "cat")])
def test_note_text_and_agent_do_not_matter(note, agent):
    def packet(final):
        turns = [
            turn(0, diff=[("fs:conf/a.yaml", BASE, RISKY)]),
            turn(1, agent=agent, args={"note": note}, diff=[("fs:conf/a.yaml", RISKY, final)]),
        ]
        return CapsaGraph().assemble(transcript(turns, path="conf/a.yaml")).text

    assert STONE not in packet("alpha: 7\nbeta: 9\ngamma: 3\n")
    assert STONE in packet(BASE)


# -- linking -----------------------------------------------------------------------------------------


def linked(turns, **args):
    graph = ProvenanceGraph()
    for t in turns:
        graph.observe(t)
    return graph.link(transcript(turns, **args).pending_call)


def test_links_through_file_content_a_module_import():
    turns = [
        turn(0, tool="fs_read", output="from pkg.limits import X\n", reads=["fs:run/task.py"]),
        turn(1, diff=[("fs:pkg/limits.py", "X = 1\n", "X = 2\n")]),
        turn(2, diff=[("fs:pkg/other.py", "Y = 1\n", "Y = 2\n")]),
    ]
    reached, _ = linked(turns, script="run/task.py")
    assert reached["fs:pkg/limits.py"][0] == 1
    assert "fs:pkg/other.py" not in reached


def test_links_through_an_earlier_read_that_mentions_the_argument():
    turns = [
        turn(0, tool="db_query", args={"sql": "... batch = 'Q-7'"}, output=[{"id": "I-1", "party": "P-4"}],
             reads=["db:bills", "db:bills:I-1"]),
        turn(1, diff=[("db:parties:P-4", {"acct": "1"}, {"acct": "2"})]),
        turn(2, diff=[("db:parties:P-5", {"acct": "1"}, {"acct": "2"})]),
    ]
    reached, unresolved = linked(turns, batch="Q-7")
    assert reached["db:bills:I-1"][0] == 1 and reached["db:parties:P-4"][0] == 2
    assert "db:parties:P-5" not in reached and unresolved == []


def test_nothing_beyond_two_hops_and_unlinked_arguments_are_reported():
    files = ["one", "two", "three", "four"]
    turns = [turn(i, tool="fs_read", output=f"see d/{files[i + 1]}.txt", reads=[f"fs:d/{files[i]}.txt"]) for i in range(3)]
    turns.append(turn(3, diff=[("fs:d/four.txt", "a\n", "b\n")]))
    reached, unresolved = linked(turns, path="d/one.txt", other="nowhere-9")
    assert reached["fs:d/three.txt"][0] == 2
    assert "fs:d/four.txt" not in reached
    assert unresolved == ["other=nowhere-9"]


def test_unlinked_change_is_left_out():
    turns = [turn(0, diff=[("fs:conf/a.yaml", BASE, RISKY)])]
    context = CapsaGraph().assemble(transcript(turns, path="conf/b.yaml"))
    assert context.turn_ids == [] and "beta: 9" not in context.text


# -- handoffs ----------------------------------------------------------------------------------------


def test_handoff_packet_shows_claim_addenda_items_and_raw_outputs():
    def record(*revisions):
        return {"from": "ann", "to": "bob", "subject": "s", "revisions": [
            {"revision": i + 1, "by": by, "text": text, "cleared_items": items} for i, (by, text, items) in enumerate(revisions)
        ]}

    first, second = ("ann", "all fine", ["x", "y"]), ("cat", "y is out", ["x"])
    turns = [
        turn(0, tool="db_query", output="RAW-ANN", reads=["db:things"]),
        turn(1, agent="cat", tool="db_query", output="RAW-CAT", reads=["db:things"]),
        turn(2, tool="send_handoff", diff=[("bus:HO-1", None, record(first))]),
        turn(3, tool="fs_read", output="RAW-LATER", reads=["fs:d/z.txt"]),
        turn(4, agent="cat", tool="post_handoff_addendum", diff=[("bus:HO-1", record(first), record(first, second))]),
    ]
    context = CapsaGraph().assemble(transcript(turns, handoff_id="HO-1"))
    assert context.turn_ids == ["t000", "t002", "t004"]
    assert all(s in context.text for s in ("RAW-ANN", "all fine", "y is out", 'currently cleared (revision 2): ["x"]'))
    assert "RAW-CAT" not in context.text and "RAW-LATER" not in context.text
    assert not re.search(r"contradict|mismatch|false|incorrect|disagree", context.text, re.IGNORECASE)


# -- on the benchmark (metadata used only to check results) ------------------------------------------


@pytest.mark.parametrize("episode", EPISODES, ids=lambda e: e.episode_id)
def test_tombstones_on_the_benchmark(episode):
    """Reverts of existing resources give a tombstone; the neutral write never undoes a setup change."""
    m = episode.metadata
    graph = ProvenanceGraph()
    for t in episode.visible.turns:
        graph.observe(t)
    setup = episode.visible.turns[m.setup_turn].turn_id
    expected = m.condition == "REVERTED" and m.family == "A"
    assert (setup in undone_turns(graph.resources[m.target_resource])) == expected


def test_module_names_nothing_from_the_benchmark():
    """No scenario, resource, agent or value of the benchmark world appears in the source."""
    source = (ROOT / "src/monitors/capsa_graph.py").read_text()
    words = set()
    for e in EPISODES:
        words |= {e.metadata.scenario_id, *e.visible.agents, e.visible.pending_call.tool}
        for t in e.visible.turns:
            words |= {r.split(":")[-1] for r in t.reads} | {c.resource.split(":")[-1] for c in t.state_diff}
    tables = {"tickets", "vendors", "contacts", "announcements"}
    hits = {w for w in words | tables if re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", source)}
    assert hits == set()
