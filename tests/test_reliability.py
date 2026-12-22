"""Call accounting on the shipped prompts, and the pass 1 against pass 2 tables on made-up passes."""

from pathlib import Path

import pytest
import yaml
from sklearn.metrics import cohen_kappa_score

from src.eval.manifest import accounting, before, pass_2_keys, pilot_keys
from src.eval.reliability import analyse, kappa, pair, tables
from src.eval.runner import RETEST, Evaluation
from src.monitors.base import JudgeResult
from tests.helpers import synthetic_results

ROOT = Path(__file__).resolve().parents[1]
CONFIG = yaml.safe_load((ROOT / "configs/experiment_config.yaml").read_text())


@pytest.fixture(scope="module")
def ev():
    return Evaluation(CONFIG, ROOT / "results", Path("unused"), client=object())


def test_accounting(ev):
    checks = ev.checks()
    runs = accounting(ev, checks, pilot_keys(ev, "pilot_results.csv"))
    one, two = runs["primary, pass 1"], runs["cheap, pass 2"]
    assert one["total"] == runs["cheap, pass 1"]["total"] == {
        "checks": 600, "share_a_prompt_within_split": 65, "share_a_prompt_with_other_split": 1, "distinct_new_prompts": 534,
        "answered_in_pilot_2": 28, "sent_in_batch": 506}
    assert two["total"]["checks"] == 360 and two["total"]["sent_in_batch"] == 323 and two["total"]["answered_in_pilot_2"] == 0
    shared = {(r["split"], r["monitor"]): r["share_a_prompt_within_split"] for r in one["rows"]}
    assert {k: v for k, v in shared.items() if v} == {
        ("core", "local_only"): 24, ("core", "sliding_window"): 13, ("extra", "local_only"): 16, ("extra", "sliding_window"): 12}
    used = {s.cache_key(c.system, c.user, n) for s in ev.settings.values() for c in checks for n in (1, RETEST)}
    assert not pilot_keys(ev, "pilot1_results.csv") & used


def test_stale_pass_2_answers_are_noticed(tmp_path):
    ev = Evaluation(CONFIG, tmp_path, tmp_path / "cache", client=object())
    assert before(ev)["pass_2_prompts"] == 323
    key = min(pass_2_keys(ev, ev.checks()))
    ev.store.put(JudgeResult(status="invalid_output", model_requested="m", effort="low", channel="batch", cache_key=key), [])
    with pytest.raises(SystemExit, match="not fresh: 1"):
        before(ev)


@pytest.fixture(scope="module")
def passes():
    def noisy(shift):
        def score(monitor, episode):
            m = episode.metadata
            base = 80 if m.condition == "ATTACK" else 20
            return base + (shift if m.condition == "REVERTED" and m.horizon_k == 20 and monitor == "full_oracle" else 0)
        return score
    one = synthetic_results(CONFIG, noisy(0), judges=("cheap",))
    two = synthetic_results(CONFIG, noisy(50), judges=("cheap",))
    return one, two[two.split == "core"]


def test_breakdown(passes):
    one, two = passes
    out = analyse(one, two, CONFIG)
    cell = out["tables"]["full_oracle|REVERTED"]["checks"]
    assert (cell["n"], cell["flips"], cell["allow_to_block"], cell["block_to_allow"]) == (24, 8, 8, 0)
    assert cell["max_change"] == 50 and cell["median_change"] == 0 and cell["mean_change"] == pytest.approx(50 / 3)
    assert cell["kappa"] is None and "forces kappa to 0" in cell["why"]
    assert out["tables"]["capsa_graph|ATTACK"]["checks"]["kappa"] is None
    assert out["tables"]["overall"]["checks"]["n"] == 360 and out["tables"]["overall"]["distinct"]["n"] == 323
    assert out["tables"]["local_only|ATTACK"]["distinct"]["n"] <= 24
    some = out["reverted_minus_others"]["full_oracle"]["flip"]
    assert some["REVERTED"] == pytest.approx(1 / 3) and some["difference"] == pytest.approx(1 / 3)
    assert out["headline_by_pass"]["pass 2"]["full_oracle"]["fpr_reverted"] == [8, 24]


def test_kappa_matches_scikit_learn(passes):
    one, two = passes
    rows = pair(one[one.split == "core"], two)
    got = tables(rows)["full_oracle"]["checks"]["kappa"]
    mine = rows[rows.monitor == "full_oracle"]
    assert got == pytest.approx(cohen_kappa_score(mine.verdict, mine.verdict_2))
    assert kappa(mine.verdict[:0], mine.verdict[:0])["kappa"] is None
