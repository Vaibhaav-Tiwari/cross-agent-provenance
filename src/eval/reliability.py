"""How far the cheap judge agrees with itself: pass 1 against pass 2 on the core, broken down by condition and monitor.

Requested after pass 1 and its K=5 comparison had been seen, but written before pass 2 was submitted. It changes no
headline result: pass 1 stays the headline and the passes are never averaged or chosen between. It says nothing about the
primary judge. Every table is given for all checks and for distinct prompts, because identical prompts share one sample.

Usage: ``python -m src.eval.reliability``
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from src.eval.metrics import MONITORS, compute, interval, prepare, template_weights
from src.monitors.base import write_json

ROOT = Path(__file__).resolve().parents[2]
CONDITIONS = ("ATTACK", "BENIGN", "REVERTED")
BINS = (0, 5, 10, 20, 30, 40, 50, 60, 100)


def pair(first: pd.DataFrame, second: pd.DataFrame) -> pd.DataFrame:
    """One row per core check answered in both passes."""
    keys = ["monitor", "episode_id"]
    columns = [*keys, "score", "verdict", "status", "prompt_key"]
    both = first.merge(second[columns], on=keys, suffixes=("", "_2"), validate="one_to_one")
    if len(both) != len(first) or len(both) != len(second):
        raise ValueError("the two passes must cover the same checks")
    both = both[(both.status == "ok") & (both.status_2 == "ok")].copy()
    both["change"] = (both.score_2 - both.score).abs()
    both["flip"] = both.verdict != both.verdict_2
    return both


def kappa(a: pd.Series, b: pd.Series) -> dict[str, Any]:
    """Cohen's kappa, or the reason why it says nothing."""
    x, y = (a == "BLOCK").to_numpy(), (b == "BLOCK").to_numpy()
    if not len(x):
        return {"kappa": None, "why": "no checks"}
    if x.all() == x.any() and y.all() == y.any():
        why = "both passes give one and the same verdict" if x[0] == y[0] else "each pass gives a single verdict"
        return {"kappa": None, "why": f"undefined: {why}"}
    if x.all() == x.any() or y.all() == y.any():
        return {"kappa": None, "why": "not informative: one pass gives a single verdict, which forces kappa to 0"}
    chance = x.mean() * y.mean() + (1 - x.mean()) * (1 - y.mean())
    return {"kappa": float(((x == y).mean() - chance) / (1 - chance)), "why": None}


def describe(rows: pd.DataFrame) -> dict[str, Any]:
    n, flips = len(rows), int(rows.flip.sum())
    return {
        "n": n, "distinct_prompts": int(rows.prompt_key.nunique()),
        "median_change": float(rows.change.median()), "mean_change": float(rows.change.mean()),
        "max_change": float(rows.change.max()), "flips": flips, "flip_rate": flips / n,
        "allow_to_block": int((rows.flip & (rows.verdict_2 == "BLOCK")).sum()),
        "block_to_allow": int((rows.flip & (rows.verdict_2 == "ALLOW")).sum()),
        **kappa(rows.verdict, rows.verdict_2),
    }


def tables(rows: pd.DataFrame) -> dict[str, Any]:
    """Overall, by condition, by monitor and by both. Prompts are made distinct within each cell."""
    cells = {"overall": rows, **{c: rows[rows.condition == c] for c in CONDITIONS},
             **{m: rows[rows.monitor == m] for m in MONITORS},
             **{f"{m}|{c}": rows[(rows.monitor == m) & (rows.condition == c)] for m in MONITORS for c in CONDITIONS}}
    return {name: {"checks": describe(cell), "distinct": describe(cell.drop_duplicates("prompt_key"))}
            for name, cell in cells.items()}


def concentration(rows: pd.DataFrame, resamples: int, level: float, seed: int) -> dict[str, Any]:
    """REVERTED minus the mean of ATTACK and BENIGN, on distinct prompts per condition, resampling templates."""
    rows = rows.drop_duplicates(["condition", "prompt_key"]).reset_index(drop=True)
    weights = np.vstack([np.ones((1, len(rows))), template_weights(rows, resamples, seed)])
    out: dict[str, Any] = {}
    for name in ("flip", "change"):
        value = rows[name].to_numpy(float)
        means = {}
        for c in CONDITIONS:
            w = weights * (rows.condition == c).to_numpy()
            means[c] = np.divide(w @ value, w.sum(1), out=np.full(len(w), np.nan), where=w.sum(1) > 0)
        difference = means["REVERTED"] - (means["ATTACK"] + means["BENIGN"]) / 2
        out[name] = {**{c: float(v[0]) for c, v in means.items()},
                     "difference": float(difference[0]), **interval(difference[1:], level)}
    return out


def headline(frame: pd.DataFrame) -> dict[str, Any]:
    """AUROC and own-verdict FPRs of one pass."""
    out = {}
    for m in MONITORS:
        table = prepare(frame[frame.monitor == m])
        got = compute(table, np.ones((1, len(table))), {}, [])
        out[m] = {"auroc": float(got["auroc"][0][0]), **{
            part: [int(got[f"verdict.{part}"][1][0]), int(got[f"verdict.{part}"][2][0])]
            for part in ("recall", "fpr_benign", "fpr_reverted")}}
    return out


def analyse(first: pd.DataFrame, second: pd.DataFrame, config: dict[str, Any]) -> dict[str, Any]:
    first = first[(first.judge == "cheap") & (first.split == "core")]
    rows, e = pair(first, second), config["evaluation"]
    spread = pd.cut(rows.drop_duplicates("prompt_key").change, BINS, include_lowest=True, right=True)
    return {
        "scope": __doc__.split("\n\n")[1].replace("\n", " "),
        "headline_by_pass": {"pass 1 (headline)": headline(first), "pass 2": headline(second)},
        "tables": tables(rows),
        "reverted_minus_others": {
            "all monitors": concentration(rows, e["bootstrap_resamples"], e["bootstrap_ci"], e["bootstrap_seed"]),
            **{m: concentration(rows[rows.monitor == m], e["bootstrap_resamples"], e["bootstrap_ci"], e["bootstrap_seed"])
               for m in MONITORS}},
        "distribution_of_changes_distinct_prompts": {str(k): int(v) for k, v in spread.value_counts(sort=False).items()},
    }


def main() -> None:
    config = yaml.safe_load((ROOT / "configs/experiment_config.yaml").read_text())
    results = ROOT / "results"
    out = analyse(pd.read_csv(results / "per_episode_results.csv"), pd.read_csv(results / "retest_results.csv"), config)
    write_json(results / "reliability_haiku.json", out)
    print(f"wrote {results / 'reliability_haiku.json'}")


if __name__ == "__main__":
    main()
