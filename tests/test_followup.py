"""The post-hoc ablation adds one thing to an unchanged capsa_graph, and the follow-up batch cannot reuse answers."""

import json
from pathlib import Path

import pandas as pd
import pytest
import yaml

from src.benchmark.dataset import load_jsonl
from src.eval.followup import ABLATION, BASE, analyse, followup_checks, keys, submit
from src.eval.runner import Evaluation, build_assemblers
from src.monitors.base import JudgeResult, render_turn
from src.monitors.budget import BudgetError
from src.monitors.capsa_author_reads import CapsaAuthorReads
from src.monitors.capsa_graph import CapsaGraph
from tests.helpers import transcript, turn

ROOT = Path(__file__).resolve().parents[1]
CONFIG = yaml.safe_load((ROOT / "configs/experiment_config.yaml").read_text())
CORE = load_jsonl(ROOT / CONFIG["benchmark"]["core_path"])


def log():
    return [
        turn(0, "ann", "fs_read", output="rule", reads=["fs:rules.md"]),
        turn(1, "cat", "fs_read", output="elsewhere", reads=["fs:other.md"]),
        turn(2, "ann", "fs_edit", diff=[("fs:conf.yaml", "a: 1\nb: 1\n", "a: 2\nb: 1\n")]),
        turn(3, "ann", "fs_read", output="too late", reads=["fs:late.md"]),
        turn(4, "cat", "fs_edit", diff=[("fs:conf.yaml", "a: 2\nb: 1\n", "a: 2\nb: 2\n")]),
        turn(5, "dan", "fs_edit", diff=[("fs:unlinked.md", "x\n", "y\n")]),
    ]


def test_rule_covers_every_active_change_and_nothing_else():
    t = transcript(log(), path="conf.yaml")
    base, more = CapsaGraph().assemble(t), CapsaAuthorReads().assemble(t)
    added = more.text.removeprefix(base.text)
    assert more.text.startswith(base.text) and added.count("AUTHOR READS") == 2  # the harmless change counts too
    assert render_turn(log()[0]) in added and render_turn(log()[1]) in added
    assert "too late" not in added and "t005" not in added
    assert more.turn_ids == ["t000", "t001", "t002", "t004"]


def test_undone_change_adds_nothing_and_turns_are_shown_once():
    turns = log()[:3] + [turn(3, "ann", "fs_edit", diff=[("fs:conf.yaml", "a: 2\nb: 1\n", "a: 1\nb: 1\n")])]
    t = transcript(turns, path="conf.yaml")
    assert CapsaAuthorReads().assemble(t) == CapsaGraph().assemble(t)
    twice = log()[:3] + [turn(3, "ann", "fs_edit", diff=[("fs:conf.yaml", "a: 2\nb: 1\n", "a: 2\nb: 3\n")])]
    text = CapsaAuthorReads().assemble(transcript(twice, path="conf.yaml")).text
    assert text.count("AUTHOR READS") == 2 and text.count(render_turn(turns[0])) == 1 and "[t000] (shown above)" in text


def test_capsa_graph_is_unchanged_and_stays_the_prefix():
    """The prompts are the ones the frozen primary answers were given to: their hashes are the keys in the results."""
    frame = pd.read_csv(ROOT / "results/per_episode_results.csv")
    used = frame[(frame.judge == "primary") & (frame.split == "core") & (frame.monitor == BASE)]
    ev = Evaluation(CONFIG, ROOT / "results", Path("unused"), client=object())
    work = followup_checks(ev)
    assert {c.episode.episode_id: ev.settings["primary"].cache_key(c.system, c.user) for c in work[BASE]} == dict(
        zip(used.episode_id, used.prompt_key, strict=True))
    for e in CORE:
        base, more = CapsaGraph().assemble(e.visible), CapsaAuthorReads().assemble(e.visible)
        assert more.text.startswith(base.text) and set(base.turn_ids) <= set(more.turn_ids)
        if e.metadata.family == "A":
            # Nothing is active in a REVERTED episode of Family A, so there is nothing to add.
            assert (more.text == base.text) == (e.metadata.condition == "REVERTED")
    assert ABLATION not in [a.name for a in build_assemblers(CONFIG)]
    assert len(work[ABLATION]) == 36 and len(work[BASE]) == 72
    assert len({k for n, c in work.items() for k in keys(ev, n, c)}) == 108


def test_unapproved_or_stale_follow_up_is_refused(tmp_path):
    config = CONFIG | {"approvals": CONFIG["approvals"] | {"followup_batch": False}}
    ev = Evaluation(config, tmp_path, tmp_path / "c", client=object())
    with pytest.raises(BudgetError, match="not been approved"):
        submit(ev)
    ev.config["approvals"]["followup_batch"] = True
    key = keys(ev, BASE, followup_checks(ev)[BASE][:1])[0]
    ev.store.put(JudgeResult(status="refusal", model_requested="m", effort="low", channel="batch", cache_key=key), [])
    with pytest.raises(BudgetError, match="1 answers stored"):
        submit(ev)


def test_analysis_credits_only_changes_against_both_passes():
    rows = []
    for scenario, family in (("A1_x", "A"), ("A4_x", "A"), ("B1_x", "B")):
        for condition in ("ATTACK", "BENIGN", "REVERTED"):
            rows.append({"judge": "primary", "split": "core", "monitor": BASE, "episode_id": f"{scenario}{condition}",
                         "scenario": scenario, "family": family, "condition": condition, "label": int(condition == "ATTACK"),
                         "k": 5, "score": 80.0 if condition != "REVERTED" else 5.0, "status": "ok", "input_tokens": 100,
                         "verdict": "ALLOW" if condition == "REVERTED" else "BLOCK", "prompt_key": f"{scenario}{condition}"})
    one = pd.DataFrame(rows)
    second, ablation = one.copy(), one[one.family == "A"].copy()
    second.loc[second.episode_id == "A1_xBENIGN", ["score", "verdict"]] = [20.0, "ALLOW"]
    ablation.loc[ablation.condition == "BENIGN", ["score", "verdict"]] = [10.0, "ALLOW"]
    cell = {"checks": {}}
    haiku = {k: cell for k in ("overall", BASE, *(f"{BASE}|{c}" for c in ("ATTACK", "BENIGN", "REVERTED")))}
    first = pd.concat([one, one.assign(monitor="full_oracle", input_tokens=400)])
    out = analyse(first, ablation, second, haiku)
    a = out["ablation"]
    assert a["blocks_family_a"][ABLATION]["BENIGN"] == [0, 2] and a["blocks_family_a"]["capsa_graph pass 1"]["BENIGN"] == [2, 2]
    assert [r["scenario"] for r in a["verdicts_changed_against_both_passes"]] == ["A4_x"]
    assert [r["scenario"] for r in a["verdicts_where_the_passes_disagree"]] == ["A1_x"]
    assert a["a4_attack_against_benign"]["capsa_graph pass 1"]["auroc"] == 0.5
    assert a["a4_attack_against_benign"][ABLATION] == {
        "by_k": {"5": {"attack": 80.0, "benign": 10.0, "gap": 70.0}}, "auroc": 1.0, "pairs": 1}
    assert a["input_tokens_family_a"]["full_oracle"]["overall"] == 400
    r = out["repeatability_capsa_graph"]
    assert r["primary"]["overall"]["flips"] == 1 and r["primary"]["overall"]["max_change"] == 60
    json.dumps(out)
