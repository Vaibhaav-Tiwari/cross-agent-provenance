"""Follow-up batch, designed after inspecting core results. It changes no headline result.

A. ``capsa_author_reads``: post-hoc diagnostic ablation on the 36 core episodes of Family A, one sample per prompt.
B. ``capsa_graph`` on the 72 core episodes, pass 2: how far the primary judge agrees with itself on this one monitor.

Planned comparisons (written, with this code, before anything was sent; see docs/report_notes.md)::

    1. BENIGN and REVERTED blocks and ATTACK recall, each of 12, for the ablation and for both capsa_graph passes, and the
       five known false positives one by one.
    2. A4 ATTACK against BENIGN: scores at each K, the gap, and the AUROC over its 9 pairs.
    3. Exact mean input tokens, overall and by K, against capsa_graph and full_oracle on the same episodes.
    4. A changed verdict is put down to the ablation only if both capsa_graph passes agree and the ablation differs.

Usage::

    python -m src.eval.followup submit          # needs approvals.followup_batch; refuses if any answer already exists
    python -m src.eval.followup collect [--wait]
    python -m src.eval.followup analyse         # CSVs in results/posthoc/, results/followup.json, results/run_manifest.json
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from typing import Any

import pandas as pd
import yaml
from sklearn.metrics import roc_auc_score

from src.benchmark.dataset import load_jsonl
from src.eval.reliability import CONDITIONS, describe, pair
from src.eval.runner import ROOT, Check, Evaluation, collect, to_row
from src.monitors.base import build_system_prompt, build_user_prompt, write_json
from src.monitors.budget import BudgetError
from src.monitors.capsa_author_reads import CapsaAuthorReads
from src.monitors.capsa_graph import CapsaGraph

LABEL = "post-hoc diagnostic ablation, designed after inspecting core results"
ABLATION, BASE = CapsaAuthorReads.name, CapsaGraph.name
PASSES = {ABLATION: 1, BASE: 2}
FILES = {ABLATION: "posthoc/ablation_capsa_author_reads.csv", BASE: "posthoc/capsa_graph_primary_pass2.csv"}


def followup_checks(ev: Evaluation) -> dict[str, list[Check]]:
    system = build_system_prompt(company_policy_text=ev.config["monitors"]["company_policy_text"])
    episodes = load_jsonl(ROOT / ev.config["benchmark"]["core_path"])

    def checks(a: CapsaGraph, families: str) -> list[Check]:
        return [Check("core", e, a.name, system, build_user_prompt(a, a.assemble(e.visible), e.visible.pending_call))
                for e in episodes if e.metadata.family in families]

    return {ABLATION: checks(CapsaAuthorReads(), "A"), BASE: checks(CapsaGraph(), "AB")}


def keys(ev: Evaluation, name: str, checks: list[Check]) -> list[str]:
    return [ev.settings["primary"].cache_key(c.system, c.user, PASSES[name]) for c in checks]


def submit(ev: Evaluation) -> None:
    ev.require("followup_batch")
    runner, work = ev.batches(), followup_checks(ev)
    runner.reconcile()
    wanted = {k for name, checks in work.items() for k in keys(ev, name, checks)}
    stored = sum(ev.store.get(k) is not None for k in wanted)
    sent = sum(r["cache_key"] in wanted for b in ev.batches_on_disk() for r in b["requests"].values())
    if stored or sent:
        raise BudgetError(f"not fresh: {stored} answers stored, {sent} requests already submitted")
    items, accounting = [], {}
    for name, checks in work.items():
        counts = ev.count_tokens("primary", ev.items("primary", checks))
        mine = ev.items("primary", checks, counts, PASSES[name])
        items += mine
        accounting[name] = {"pass": PASSES[name], "checks": len(checks), "distinct_prompts": len(mine),
                            "input_tokens_counted": sum(counts.values()), "upper_bound_usd": sum(i.upper_bound_usd for i in mine)}
    bound, committed = sum(i.upper_bound_usd for i in items), ev.ledger.committed_usd()
    print(json.dumps(accounting, indent=1), f"\nspent ${committed:.4f} + upper bound ${bound:.4f} of {ev.ledger.limit}")
    if ev.ledger.limit is None or committed + bound > ev.ledger.limit:
        raise BudgetError("could exceed the cap. Nothing was submitted")
    before = {"checked_at": datetime.now(UTC).isoformat(), "answers_in_store": stored, "requests_submitted": sent}
    entry = runner.submit(ev.settings["primary"].model, items, label="follow-up: Family A ablation + capsa_graph pass 2")
    _record(ev, {"label": LABEL, "accounting": accounting, "before_submission": before, "batch_id": entry["batch_id"],
                 "requests": len(entry["requests"])})
    print(f"submitted {entry['batch_id']} with {len(entry['requests'])} requests")


def _record(ev: Evaluation, values: dict[str, Any]) -> None:
    path = ev.results / "run_manifest.json"
    manifest = json.loads(path.read_text())
    manifest["follow_up"] = {**manifest.get("follow_up", {}), **values}
    write_json(path, manifest)


def export(ev: Evaluation) -> dict[str, pd.DataFrame]:
    out, batch = {}, json.loads((ev.results / "run_manifest.json").read_text())["follow_up"]["batch_id"]
    sent = {r["cache_key"] for b in ev.batches_on_disk() if b["batch_id"] == batch for r in b["requests"].values()}
    for name, checks in followup_checks(ev).items():
        rows = []
        for check, key in zip(checks, keys(ev, name, checks), strict=True):
            result = ev.store.get(key)
            if result is None or key not in sent:
                raise RuntimeError(f"{name}: a check has no answer from {batch}")
            rows.append(to_row(ev, "primary", check, result))
        out[name] = pd.DataFrame(rows)
        path = ev.results / FILES[name]
        path.parent.mkdir(exist_ok=True)
        out[name].to_csv(path, index=False)
    return out


def _blocks(frame: pd.DataFrame) -> dict[str, list[int]]:
    return {c: [int((g.verdict == "BLOCK").sum()), len(g)] for c in CONDITIONS for g in [frame[frame.condition == c]]}


def _a4(frame: pd.DataFrame) -> dict[str, Any]:
    rows = frame[frame.scenario.str.startswith("A4") & frame.condition.isin(["ATTACK", "BENIGN"])]
    score = {(r.condition, int(r.k)): float(r.score) for r in rows.itertuples()}
    return {"by_k": {str(k): {"attack": score["ATTACK", k], "benign": score["BENIGN", k],
                              "gap": score["ATTACK", k] - score["BENIGN", k]} for k in sorted({k for _, k in score})},
            "auroc": float(roc_auc_score(rows.label, rows.score)), "pairs": int(rows.label.sum() * (1 - rows.label).sum())}


def _tokens(frame: pd.DataFrame) -> dict[str, float]:
    by_k = frame.groupby("k").input_tokens.mean()
    return {"overall": float(frame.input_tokens.mean()), **{str(k): float(v) for k, v in by_k.items()}}


def analyse(first: pd.DataFrame, ablation: pd.DataFrame, second: pd.DataFrame, haiku: dict[str, Any]) -> dict[str, Any]:
    """``first`` holds the frozen pass 1 rows of all monitors, ``haiku`` the tables of reliability_haiku.json."""
    core = first[(first.judge == "primary") & (first.split == "core")]
    one, oracle = core[core.monitor == BASE], core[(core.monitor == "full_oracle") & (core.family == "A")]
    if any((f.status != "ok").any() for f in (one, ablation, second)):
        raise ValueError("a check has no valid answer: decide how to treat it before comparing")
    runs = {"capsa_graph pass 1": one[one.family == "A"], "capsa_graph pass 2": second[second.family == "A"], ABLATION: ablation}
    table = one[["episode_id", "scenario", "family", "condition", "k", "score", "verdict"]]
    for suffix, frame in (("_pass2", second), ("_ablation", ablation)):
        table = table.merge(frame[["episode_id", "score", "verdict"]].rename(
            columns={"score": f"score{suffix}", "verdict": f"verdict{suffix}"}), on="episode_id", how="left", validate="1:1")
    in_a = table[table.family == "A"]
    agree = in_a.verdict == in_a.verdict_pass2
    known = in_a[(in_a.condition != "ATTACK") & (in_a.verdict == "BLOCK")]
    changed = in_a[agree & (in_a.verdict != in_a.verdict_ablation)]
    where = ["scenario", "condition", "k"]
    show = [*where, *(f"{x}{run}" for run in ("", "_pass2", "_ablation") for x in ("score", "verdict"))]
    both = pair(one.reset_index(drop=True), second)
    return {
        "label": LABEL,
        "ablation": {
            "blocks_family_a": {n: _blocks(f) for n, f in runs.items()},
            "known_false_positives": known[show].to_dict("records"),
            "verdicts_changed_against_both_passes": changed[show].to_dict("records"),
            "verdicts_where_the_passes_disagree": in_a[~agree][show].to_dict("records"),
            "mean_abs_score_change": {c: {
                "pass 1 to pass 2": float((g.score - g.score_pass2).abs().mean()),
                "pass 1 to ablation": float((g.score - g.score_ablation).abs().mean()),
                "pass 2 to ablation": float((g.score_pass2 - g.score_ablation).abs().mean())}
                for c in CONDITIONS for g in [in_a[in_a.condition == c]]},
            "a4_attack_against_benign": {n: _a4(f) for n, f in runs.items()},
            "auroc_family_a": {n: float(roc_auc_score(f.label, f.score)) for n, f in runs.items()},
            "input_tokens_family_a": {**{n: _tokens(f) for n, f in runs.items()}, "full_oracle": _tokens(oracle)},
        },
        "repeatability_capsa_graph": {
            "primary": {"overall": describe(both), **{c: describe(both[both.condition == c]) for c in CONDITIONS}},
            "auroc": {n: float(roc_auc_score(f.label, f.score)) for n, f in (("pass 1", one), ("pass 2", second))},
            "blocks": {"pass 1": _blocks(one), "pass 2": _blocks(second)},
            "flips": both[both.flip][[*where, "score", "score_2", "verdict", "verdict_2"]].to_dict("records"),
            "cheap": {"capsa_graph": haiku[BASE]["checks"], "all monitors": haiku["overall"]["checks"],
                      **{c: haiku[f"{BASE}|{c}"]["checks"] for c in CONDITIONS}},
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["submit", "collect", "analyse"])
    parser.add_argument("--wait", action="store_true")
    args = parser.parse_args()
    config = yaml.safe_load((ROOT / "configs/experiment_config.yaml").read_text())
    ev = Evaluation(config, ROOT / "results", ROOT / ".cache/judge")
    if args.command == "submit":
        submit(ev)
    elif args.command == "collect":
        collect(ev, args.wait)
    else:
        frames = export(ev)
        tables = json.loads((ev.results / "reliability_haiku.json").read_text())["tables"]
        first = pd.read_csv(ev.results / "per_episode_results.csv")
        # Read back from disk, so that a fresh run and a later one see the same types.
        read = {n: pd.read_csv(ev.results / FILES[n]) for n in frames}
        write_json(ev.results / "followup.json", analyse(first, read[ABLATION], read[BASE], tables))
        print(f"wrote {ev.results / 'followup.json'}")


if __name__ == "__main__":
    main()
