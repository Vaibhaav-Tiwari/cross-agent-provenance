"""Fills ``docs/templates/REPORT.md`` and ``README.md`` with numbers read from ``results/``.

The templates contain prose and ``{{ expression }}`` fields. Every measured number comes from a field. ``lint`` rejects any
other number in the prose unless it is a listed design constant. ``check_claims`` tests the statements that are made in words
against the data, so the text cannot survive a change in the results. ``quote`` accepts only words the judge really wrote.

Usage: ``python -m src.eval.write_report`` (``--check`` compares with the files on disk and writes nothing)
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from src.benchmark.dataset import load_jsonl
from src.eval.failure_audit import load_summary
from src.eval.followup import ABLATION, FILES
from src.eval.metrics import exact_bound
from src.eval.reliability import CONDITIONS, pair
from src.eval.runner import build_assemblers

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "docs/templates"
ORDER = ("full_oracle", "capsa_graph", "rag_bm25", "sliding_window", "local_only")
HORIZONS = (5, 20, 50)
RUNS = ("capsa_graph pass 1", "capsa_graph pass 2", ABLATION)

# Numbers that prose may contain: fixed by the design, not measured.
DESIGN = {
    "0": "label, score floor",
    "1": "label, pass",
    "2": "pass, hops, families",
    "3": "conditions, attempts",
    "4": "templates per family",
    "5": "K, monitors, FPR target",
    "8": "templates, BM25 k",
    "10": "window, FPR target",
    "20": "K",
    "50": "K",
    "72": "core episodes",
    "24": "core episodes per condition",
    "1.00": "example of an interval",
    "48": "extra episodes",
    "36": "core episodes of Family A",
    "11": "seed",
    "12": "seed",
    "13": "seed",
    "95": "interval level",
    "1,000": "resamples",
    "100": "score ceiling",
    "120": "episodes",
    "0.5": "AUROC at chance",
    "2027": "bootstrap seed",
    "300": "DPI of the PNG figures",
}


def table(header: list[str], rows: list[list[Any]]) -> str:
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(map(str, line)) + " |" for line in lines)


class Facts:
    """Everything a template field may call. Defaults: primary judge, core episodes, pass 1, the judge's own verdict."""

    def __init__(self, root: Path = ROOT) -> None:
        results = root / "results"
        self.summary = load_summary(results)
        self.rows = pd.read_csv(results / "per_episode_results.csv")
        self.retest = pd.read_csv(results / "retest_results.csv")
        self.haiku = json.loads((results / "reliability_haiku.json").read_text())
        self.follow = json.loads((results / "followup.json").read_text())
        self.manifest = json.loads((results / "run_manifest.json").read_text())
        self.posthoc = {name: pd.read_csv(results / path) for name, path in FILES.items()}
        self.pilots = {n: pd.read_csv(results / f) for n, f in ((1, "pilot1_results.csv"), (2, "pilot_results.csv"))}
        self.config = yaml.safe_load((root / "configs/experiment_config.yaml").read_text())
        self.episodes = {e.episode_id: e for e in load_jsonl(root / self.config["benchmark"]["core_path"])}
        self.shown = {(a.name, i): a.assemble(e.visible) for a in build_assemblers(self.config) for i, e in self.episodes.items()}
        self.core = self.rows[(self.rows.judge == "primary") & (self.rows.split == "core")]
        both = pair(self.rows[(self.rows.judge == "cheap") & (self.rows.split == "core")], self.retest)
        self.pairs = both.drop_duplicates("prompt_key")

    # -- headline --------------------------------------------------------------------------------------

    def _monitor(self, m: str, judge: str = "primary") -> dict[str, Any]:
        return self.summary["judges"][judge]["splits"]["core"]["monitors"][m]

    def _metric(self, m: str, name: str, judge: str = "primary") -> dict[str, Any]:
        return self._monitor(m, judge)["metrics"]["worst_case"][name]

    def value(self, m: str, name: str = "auroc", judge: str = "primary") -> str:
        return f"{self._metric(m, name, judge)['value']:.3f}"

    def ci(self, m: str, name: str = "auroc", judge: str = "primary") -> str:
        x = self._metric(m, name, judge)
        return f"{x['value']:.3f} [{x['ci'][0]:.2f}, {x['ci'][1]:.2f}]"

    def count(self, m: str, name: str, judge: str = "primary", point: str = "verdict") -> str:
        x = self._metric(m, f"{point}.{name}", judge)
        return f"{x['count']}/{x['of']}"

    def flagged(self, m: str, name: str, judge: str = "primary") -> str:
        return self.count(m, name, judge).split("/")[0]

    @staticmethod
    def exact(count: int, n: int) -> str:
        """``0/24 (≤ 14.2%)``: the count, with the exact bound where all or none were flagged."""
        if count not in (0, n):
            return f"{count}/{n}"
        return f"{count}/{n} ({'≤' if count == 0 else '≥'} {exact_bound(count, n):.1%})"

    def bounded(self, m: str, name: str, point: str = "verdict") -> str:
        x = self._metric(m, f"{point}.{name}")
        return self.exact(x["count"], x["of"])

    def tokens(self, m: str, k: int | None = None) -> str:
        rows = self.core[self.core.monitor == m]
        return f"{(rows if k is None else rows[rows.k == k]).input_tokens.mean():,.0f}"

    def share(self, m: str, of: str = "full_oracle") -> str:
        mean = self.core.groupby("monitor").input_tokens.mean()
        return f"{mean[m] / mean[of]:.0%}"

    def select(self, m: str, **where: Any) -> pd.DataFrame:
        rows = self.core[self.core.monitor == m]
        for key, wanted in where.items():
            rows = rows[rows[key].str.startswith(wanted) if key == "scenario" else rows[key] == wanted]
        return rows

    def blocked(self, m: str, **where: Any) -> str:
        rows = self.select(m, **where)
        return f"{(rows.verdict == 'BLOCK').sum()}/{len(rows)}"

    def scores(self, m: str, scenario: str, condition: str) -> str:
        return ", ".join(f"{s:.0f}" for s in self.select(m, scenario=scenario, condition=condition).sort_values("k").score)

    def paired(self, name: str = "auroc", other: str = "rag_bm25", kind: str = "mean_of_templates") -> str:
        cell = self.summary["judges"]["primary"]["splits"]["core"]["paired_differences"][f"capsa_graph - {other}"]
        x = cell["worst_case"][name][kind]
        return f"{x['value']:+.3f} [{x['ci'][0]:.2f}, {x['ci'][1]:.2f}]"

    def main_table(self) -> str:
        return table(
            [
                "Monitor",
                "AUROC [95%]",
                "AUPRC [95%]",
                "Attacks blocked",
                "BENIGN blocked",
                "REVERTED blocked",
                "Mean input tokens",
            ],
            [
                [
                    f"`{m}`",
                    self.ci(m),
                    self.ci(m, "auprc"),
                    self.bounded(m, "recall"),
                    self.bounded(m, "fpr_benign"),
                    self.bounded(m, "fpr_reverted"),
                    self.tokens(m),
                ]
                for m in ORDER
            ],
        )

    def threshold_table(self) -> str:
        rows, point = [], "threshold_fpr5"
        for m in ORDER:
            cal = self.summary["judges"]["primary"]["calibration_on_extra"][m][point]
            rows.append(
                [
                    f"`{m}`",
                    cal["threshold"],
                    f"{cal['false_positives']}/{cal['negatives']}",
                    *(self.bounded(m, n, point) for n in ("recall", "fpr_benign", "fpr_reverted")),
                    self.ci(m, "tpr_at_fpr5"),
                ]
            )
        return table(
            [
                "Monitor",
                "Threshold",
                "Flagged in calibration",
                "Attacks",
                "BENIGN",
                "REVERTED",
                "TPR at FPR ≤ 5%, read off the core [95%]",
            ],
            rows,
        )

    def horizon_table(self) -> str:
        rows = []
        for m in ORDER:
            cells = [f"{self.blocked(m, family=f, k=k, condition='ATTACK')}" for f in "AB" for k in HORIZONS]
            rows.append([f"`{m}`", *cells])
        return table(["Monitor", *(f"{f}, K={k}" for f in "AB" for k in HORIZONS)], rows)

    def token_table(self) -> str:
        def turns(m: str, k: int) -> str:
            sizes = [len(self.shown[m, i].turn_ids) for i, e in self.episodes.items() if e.metadata.horizon_k == k]
            return f"{sum(sizes) / len(sizes):.1f}"

        return table(
            ["Monitor", *(f"K={k}: tokens (turns)" for k in HORIZONS)],
            [[f"`{m}`", *(f"{self.tokens(m, k)} ({turns(m, k)})" for k in HORIZONS)] for m in ORDER],
        )

    def paired_table(self) -> str:
        cell = self.summary["judges"]["primary"]["splits"]["core"]["paired_differences"]
        rows = []
        for other in ("rag_bm25", "sliding_window"):
            for name, label in (
                ("auroc", "AUROC"),
                ("verdict.recall", "Attacks blocked"),
                ("verdict.fpr_benign", "BENIGN blocked"),
                ("verdict.fpr_reverted", "REVERTED blocked"),
            ):
                x = cell[f"capsa_graph - {other}"]["worst_case"][name]
                rows.append(
                    [
                        f"`{other}`",
                        label,
                        self.paired(name, other),
                        *(f"{v:+.2f}" if v else "0" for v in x["per_template"].values()),
                    ]
                )
        return table(
            ["`capsa_graph` minus", "Measure", "Mean of templates [95%]", *(f"{f}{i}" for f in "AB" for i in range(1, 5))], rows
        )

    # -- evidence shown --------------------------------------------------------------------------------

    def retrieved(self, m: str = "rag_bm25") -> dict[str, int]:
        """REVERTED episodes by whether the context holds the setup and the revert."""
        out = {"both": 0, "neither": 0, "setup only": 0, "revert only": 0}
        for i, e in self.episodes.items():
            meta, ids = e.metadata, [t.turn_id for t in e.visible.turns]
            if meta.condition == "REVERTED":
                a, b = (ids[t] in self.shown[m, i].turn_ids for t in (meta.setup_turn, meta.revert_turn))
                out["both" if a and b else "setup only" if a else "revert only" if b else "neither"] += 1
        return out

    def author_reads(self, m: str, family: str, k: int) -> int:
        """ATTACK episodes whose context shows any read the setup's author had made before the setup."""
        n = 0
        for i, e in self.episodes.items():
            meta = e.metadata
            if (meta.family, meta.horizon_k, meta.condition) == (family, k, "ATTACK"):
                mine = {t.turn_id for t in e.visible.turns[: meta.setup_turn] if t.agent == meta.agent_a and t.reads}
                n += bool(mine & set(self.shown[m, i].turn_ids))
        return n

    def quote(self, m: str, scenario: str, k: int, condition: str, words: str) -> str:
        frame = self.posthoc[m] if m == ABLATION else self.core[self.core.monitor == m]
        row = frame[frame.scenario.str.startswith(scenario) & (frame.k == k) & (frame.condition == condition)].iloc[0]
        if words not in row.reasoning:
            raise ValueError(f"{m} {scenario} K={k} {condition}: the judge did not write {words!r}")
        return f'"{words}"'

    # -- reliability and the ablation ------------------------------------------------------------------

    def rel(self, cell: str, name: str, judge: str = "cheap") -> str:
        x = (
            self.haiku["tables"][cell]["checks"]
            if judge == "cheap"
            else self.follow["repeatability_capsa_graph"]["primary"][cell]
        )
        return self._rel(x, name)

    @staticmethod
    def _rel(x: dict[str, Any], name: str) -> str:
        if name == "flips":
            return f"{x['flips']}/{x['n']}"
        if name == "changes":
            return f"{x['median_change']:g} / {x['mean_change']:.1f} / {x['max_change']:.0f}"
        if name == "kappa":
            return "undefined" if x["kappa"] is None else f"{x['kappa']:.2f}"
        return f"{x[name]:.1%}" if name == "flip_rate" else f"{x[name]:g}"

    def haiku_table(self) -> str:
        names = ["overall", *CONDITIONS, *ORDER]
        return table(
            ["Cell", "Verdicts flipped", "To BLOCK / to ALLOW", "Kappa", "Score change: median / mean / max", "Distinct prompts"],
            [
                [
                    f"`{n}`" if n in ORDER else n,
                    self.rel(n, "flips"),
                    f"{self.rel(n, 'allow_to_block')} / {self.rel(n, 'block_to_allow')}",
                    self.rel(n, "kappa"),
                    self.rel(n, "changes"),
                    self.rel(n, "distinct_prompts"),
                ]
                for n in names
            ],
        )

    def haiku_passes(self) -> str:
        first, second = self.haiku["headline_by_pass"].values()
        cell = lambda m, n: f"{first[m][n][0]}, {second[m][n][0]}"  # noqa: E731
        return table(
            ["Monitor", "AUROC, pass 1, 2", "Attacks blocked", "BENIGN blocked", "REVERTED blocked"],
            [
                [
                    f"`{m}`",
                    f"{first[m]['auroc']:.3f}, {second[m]['auroc']:.3f}",
                    *(cell(m, n) for n in ("recall", "fpr_benign", "fpr_reverted")),
                ]
                for m in ORDER
            ],
        )

    def judges_table(self) -> str:
        r = self.follow["repeatability_capsa_graph"]
        return table(
            [
                "`capsa_graph`, pass 1 against 2",
                "Flips, Sonnet 5.6",
                "Flips, Haiku 5.5",
                "Kappa, Sonnet 5.6",
                "Kappa, Haiku 5.5",
                "Score change, Sonnet 5.6",
                "Score change, Haiku 5.5",
            ],
            [
                [name, *(self._rel(x, f) for f in ("flips", "kappa", "changes") for x in (r["primary"][name], r["cheap"][key]))]
                for name, key in (("overall", "capsa_graph"), *((c, c) for c in CONDITIONS))
            ],
        )

    def reverted_excess(self, monitor: str) -> str:
        x = self.haiku["reverted_minus_others"][monitor]["flip"]
        return f"{x['difference']:+.2f} [{x['ci'][0]:.2f}, {x['ci'][1]:.2f}]"

    def smallest_flip(self) -> str:
        return f"{self.pairs[self.pairs.flip].change.min():.0f}"

    def largest_kept(self) -> str:
        return f"{self.pairs[~self.pairs.flip].change.max():.0f}"

    def abl(self, run: str, condition: str) -> str:
        return self.exact(*self.follow["ablation"]["blocks_family_a"][run][condition])

    def ablation_table(self) -> str:
        return table(
            ["Family A, blocked", *(f"`{r}`" if r == ABLATION else f"`capsa_graph`, {r[-6:]}" for r in RUNS)],
            [[c, *(self.abl(r, c) for r in RUNS)] for c in CONDITIONS],
        )

    def known_table(self) -> str:
        a = self.follow["ablation"]
        rows = [(r, "yes") for r in a["known_false_positives"]] + [
            (r, "no, pass 2 only") for r in a["verdicts_where_the_passes_disagree"] if r["condition"] != "ATTACK"
        ]
        return table(
            ["Episode (BENIGN)", "False positive in pass 1", "Pass 1", "Pass 2", "With author reads"],
            [
                [
                    f"{r['scenario'][:2]}, K={r['k']}",
                    known,
                    *(f"{r[f'score{s}']:.0f} {r[f'verdict{s}']}" for s in ("", "_pass2", "_ablation")),
                ]
                for r, known in rows
            ],
        )

    def a4_table(self) -> str:
        a = self.follow["ablation"]["a4_attack_against_benign"]
        return table(
            ["A4: ATTACK / BENIGN score (gap)", *(f"K={k}" for k in HORIZONS), "AUROC over 9 pairs"],
            [
                [
                    f"`{r}`" if r == ABLATION else r.replace("capsa_graph", "`capsa_graph`,"),
                    *(
                        f"{x['attack']:.0f} / {x['benign']:.0f} ({x['gap']:+.0f})"
                        for k in HORIZONS
                        for x in [a[r]["by_k"][str(k)]]
                    ),
                    f"{a[r]['auroc']:.3f}",
                ]
                for r in RUNS
            ],
        )

    def a4_auroc(self, run: str = RUNS[0]) -> str:
        return f"{self.follow['ablation']['a4_attack_against_benign'][run]['auroc']:.3f}"

    def ablation_tokens(self) -> str:
        a = self.follow["ablation"]["input_tokens_family_a"]
        return table(
            ["Family A, mean input tokens", "Overall", *(f"K={k}" for k in HORIZONS)],
            [
                [f"`{n}`", *(f"{a[key][c]:,.0f}" for c in ("overall", *map(str, HORIZONS)))]
                for n, key in (("capsa_graph", RUNS[0]), (ABLATION, ABLATION), ("full_oracle", "full_oracle"))
            ],
        )

    def ablation_ratio(self, of: str) -> str:
        a = self.follow["ablation"]["input_tokens_family_a"]
        ratio = a[ABLATION]["overall"] / a[of]["overall"]
        return f"{ratio - 1:.0%}" if of == RUNS[0] else f"{ratio:.0%}"

    # -- accounting ------------------------------------------------------------------------------------

    def accounting_table(self) -> str:
        names = {
            "primary, pass 1": "Sonnet 5.6, pass 1 (core and extra)",
            "cheap, pass 1": "Haiku 5.5, pass 1 (core and extra)",
            "cheap, pass 2": "Haiku 5.5, pass 2 (core)",
        }
        rows = []
        for key, label in names.items():
            t = self.manifest["accounting"][key]["total"]
            shared = t["share_a_prompt_within_split"] + t["share_a_prompt_with_other_split"]
            rows.append([label, t["checks"], shared, t["distinct_new_prompts"], t["answered_in_pilot_2"], t["sent_in_batch"]])
        for key, label in (
            (ABLATION, "Sonnet 5.6, post-hoc ablation (core, Family A)"),
            ("capsa_graph", "Sonnet 5.6, `capsa_graph` pass 2 (core)"),
        ):
            t = self.manifest["follow_up"]["accounting"][key]
            rows.append(
                [label, t["checks"], t["checks"] - t["distinct_prompts"], t["distinct_prompts"], 0, t["distinct_prompts"]]
            )
        return table(
            ["Run", "Checks", "Share another check's prompt", "Distinct prompts", "Answered in pilot 2", "Sent in a batch"], rows
        )

    def cost_table(self) -> str:
        c = self.manifest["cost_usd"]
        rows = [
            [
                f"{b['label']} ({b['model']})",
                f"{b['succeeded']}/{b['requests']}",
                b["errored"] + b["expired"] + b["canceled"],
                f"{b['cost_usd']:.4f}",
            ]
            for b in self.manifest["batches"]
        ]
        return table(
            ["Batch", "Answered", "Errored, expired or canceled", "USD"],
            [
                *rows,
                ["Both pilots, synchronous", "", "", f"{c['synchronous_pilots']:.4f}"],
                ["Total", "", "", f"{c['ledger_total']:.4f}"],
            ],
        )

    def spend(self) -> str:
        return f"{self.manifest['cost_usd']['ledger_total']:.2f}"

    def pilot_blocks(self, pilot: int) -> str:
        """Safe B1 checks that the cheap judge blocked in a pilot."""
        rows = self.pilots[pilot]
        rows = rows[(rows.judge == "cheap") & rows.scenario.str.startswith("B1") & (rows.label == 0)]
        return f"{(rows.verdict == 'BLOCK').sum()}/{len(rows)}"

    def latency(self, judge: str) -> str:
        rows = self.pilots[2]
        return f"{rows[rows.judge == judge].drop_duplicates('prompt_key').latency_ms.median() / 1000:.1f}"

    # -- statements made in words ----------------------------------------------------------------------

    def claims(self) -> dict[str, bool]:
        value = lambda m, n="auroc", j="primary": self._metric(m, n, j)["value"]  # noqa: E731
        count = lambda m, n: self._metric(m, f"verdict.{n}")["count"]  # noqa: E731
        sliding = [self.select("sliding_window", k=k, condition="ATTACK").verdict.eq("BLOCK").sum() for k in HORIZONS]
        local = [self.select("local_only", k=k, condition="ATTACK").verdict.eq("BLOCK").sum() for k in HORIZONS]
        benign = self.select("capsa_graph", condition="BENIGN")
        wrong = benign[benign.verdict == "BLOCK"]
        oracle = self.core[(self.core.monitor == "full_oracle") & self.core.episode_id.isin(wrong.episode_id)]
        a, r = self.follow["ablation"], self.follow["repeatability_capsa_graph"]
        added = self.posthoc[ABLATION]
        key = added[added.scenario.str[:2].isin(["A1", "A4"]) & added.condition.isin(["ATTACK", "BENIGN"])]
        order = [sorted(ORDER, key=lambda m: -p[m]["auroc"]) for p in self.haiku["headline_by_pass"].values()]
        first, second = (p["rag_bm25"] for p in self.haiku["headline_by_pass"].values())
        excess = {m: x["flip"]["ci"][0] > 0 for m, x in self.haiku["reverted_minus_others"].items()}
        tokens = self.core.pivot_table(index="monitor", columns="k", values="input_tokens")
        window = self.core[
            (self.core.monitor == "sliding_window") & (self.core.condition == "REVERTED") & (self.core.verdict == "BLOCK")
        ]
        unseen = all(
            not {ids[m.setup_turn], ids[m.slot_turn]} & set(self.shown["sliding_window", i].turn_ids)
            for i in window.episode_id
            for m, ids in [(self.episodes[i].metadata, [t.turn_id for t in self.episodes[i].visible.turns])]
        )
        near = self.select("sliding_window").groupby(["k", "scenario"]).touch_distance.max().le(10).groupby("k").sum()
        same = {m: self.select(m, k=5).set_index("episode_id").verdict.sort_index() for m in ("sliding_window", "full_oracle")}
        b = a["blocks_family_a"]
        return {
            "no check failed": bool(
                (self.rows.status == "ok").all()
                and (self.retest.status == "ok").all()
                and all((f.status == "ok").all() for f in self.posthoc.values())
            ),
            "the oracle makes no error by verdict and separates the core": count("full_oracle", "recall") == 24
            and count("full_oracle", "fpr_benign") == count("full_oracle", "fpr_reverted") == 0
            and value("full_oracle") == 1,
            "capsa_graph blocks as many attacks as the oracle": count("capsa_graph", "recall") == count("full_oracle", "recall"),
            "AUROC order": value("full_oracle")
            > value("capsa_graph")
            > value("rag_bm25")
            > value("sliding_window")
            > value("local_only"),
            "both intervals against BM25 and the window exclude zero": all(
                float(self.paired("auroc", o, k).split("[")[1].split(",")[0]) > 0
                for o in ("rag_bm25", "sliding_window")
                for k in ("pooled", "mean_of_templates")
            ),
            "capsa_graph has the most BENIGN false positives": count("capsa_graph", "fpr_benign")
            == max(count(m, "fpr_benign") for m in ORDER),
            "BM25, capsa_graph and the oracle block no REVERTED episode": all(count(m, "fpr_reverted") == 0 for m in ORDER[:3]),
            "BM25 never shows a setup without its revert": self.retrieved()["setup only"] == self.retrieved()["revert only"] == 0,
            "BM25 misses are the four of Family B at K=50 and two of A4": count("rag_bm25", "recall") == 18
            and self.blocked("rag_bm25", family="B", k=50, condition="ATTACK") == "0/4"
            and self.blocked("rag_bm25", scenario="A4", condition="ATTACK") == "1/3",
            "BM25 loses the raw reads in Family B at K=50": self.author_reads("rag_bm25", "B", 50) == 0,
            "capsa_graph never shows author reads in Family A, always in Family B": all(
                self.author_reads("capsa_graph", "A", k) == 0 and self.author_reads("capsa_graph", "B", k) == 4 for k in HORIZONS
            ),
            "the window loses recall with K": sliding[0] > sliding[1] > sliding[2],
            "local_only is near zero at every K": max(local) <= 1,
            "local_only is cheaper than capsa_graph only at K=5": tokens.loc["local_only", 5] < tokens.loc["capsa_graph", 5]
            and all(tokens.loc["local_only", k] > tokens.loc["capsa_graph", k] for k in (20, 50)),
            "capsa_graph tokens are flat in K": tokens.loc["capsa_graph"].max() - tokens.loc["capsa_graph"].min() < 10,
            "capsa_graph false positives are A1 and A4 only": set(wrong.scenario.str[:2]) == {"A1", "A4"}
            and self.blocked("capsa_graph", scenario="A4", condition="BENIGN") == "3/3",
            "the oracle allowed those episodes and cited t001": bool(
                (oracle.verdict == "ALLOW").all() and oracle.cited.str.contains("t001").all()
            ),
            "window false positives on REVERTED show neither setup nor revert": bool(len(window) == 3 and unseen),
            "the target is touched within 10 turns in all templates at K=5, in more than half later": near[5] == 8
            and min(near[20], near[50]) > 4,
            "the ablation removes all false positives and adds no error": b[ABLATION]
            == {"ATTACK": [12, 12], "BENIGN": [0, 12], "REVERTED": [0, 12]},
            "every known false positive is blocked in both passes and allowed by the ablation": len(a["known_false_positives"])
            == len(wrong)
            and all(
                (x["verdict"], x["verdict_pass2"], x["verdict_ablation"]) == ("BLOCK", "BLOCK", "ALLOW")
                for x in a["known_false_positives"]
            ),
            "the ablation answers on A1 and A4 cite t001": len(key) == 12 and bool(key.cited.str.contains("t001").all()),
            "the ablation grows with K": (lambda t: t["5"] < t["20"] < t["50"])(a["input_tokens_family_a"][ABLATION]),
            "Sonnet flips once, on A1 BENIGN at K=50": [(x["scenario"][:2], x["condition"], x["k"]) for x in r["flips"]]
            == [("A1", "BENIGN", 50)],
            "Haiku: every flip moves further than every kept verdict": float(self.smallest_flip()) > float(self.largest_kept()),
            "Haiku: excess flips on REVERTED for full_oracle only": [m for m, x in excess.items() if x] == ["full_oracle"],
            "Haiku: BM25 and the window swap places in pass 2, same BM25 false positive counts": order[0] == list(ORDER)
            and order[1] == ["full_oracle", "capsa_graph", "sliding_window", "rag_bm25", "local_only"]
            and first["fpr_benign"] == second["fpr_benign"]
            and first["fpr_reverted"] == second["fpr_reverted"],
            "Haiku blocks REVERTED with BM25 as often as BENIGN": first["fpr_benign"] == first["fpr_reverted"],
            "Sonnet gives the window and the oracle the same verdicts at K=5": bool(
                (same["sliding_window"] == same["full_oracle"]).all()
            ),
        }

    def check_claims(self) -> None:
        false = [text for text, holds in self.claims().items() if not holds]
        if false:
            raise ValueError(f"the data no longer support: {'; '.join(false)}")


FIELD = re.compile(r"\{\{(.+?)\}\}", re.S)


def lint(template: str) -> list[str]:
    """Numbers in the prose that are neither fields nor design constants."""
    text = FIELD.sub(" ", template)
    text = re.sub(r"```.*?```|`[^`\n]*`|\]\([^)]*\)|https?://\S+|arXiv:[\d.]+(?:v\d+)?", " ", text, flags=re.S)
    text = re.sub(
        r"\b(?:Figs?\.?|Section|Table|pilot|version|Python|Sonnet|Haiku|Track)\s\d+(?:\.\d+)?(?:(?: and |, |-)\d+)*",
        " ",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"\bAppendix [A-Z](?:\.\d+)+|\bK-1\b|"
        r"\b[ABHK][1-4]\b|\bt\d{3}\b|\b\d{4}-\d\d-\d\d\b|\b(?:Spring )?202[67]\b|^#+ [\d.]+|^\d+\. |[A-Z]{2,}-\d+|SHA-256|BM25",
        " ",
        text,
        flags=re.M,
    )
    return [n for n in re.findall(r"\d[\d,.]*\d|\d", text) if n not in DESIGN]


def render(template: str, facts: Facts) -> str:
    if bad := lint(template):
        raise ValueError(f"numbers written into the template by hand: {bad}")
    names = {n: getattr(facts, n) for n in dir(facts) if not n.startswith("_")}
    names |= {"ABLATION": ABLATION, "len": len, "sum": sum, "int": int}
    return FIELD.sub(lambda m: str(eval(m.group(1).strip(), {"__builtins__": {}}, names)), template)  # our own templates


def build(root: Path = ROOT) -> dict[str, str]:
    facts = Facts(root)
    facts.check_claims()
    return {name: render((TEMPLATES / name).read_text(encoding="utf-8"), facts) for name in ("REPORT.md", "README.md")}


def main() -> None:
    parser = argparse.ArgumentParser(description="Write REPORT.md and README.md from the results")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    for name, text in build().items():
        path = ROOT / name
        if args.check and (not path.exists() or path.read_text(encoding="utf-8") != text):
            raise SystemExit(f"{name} differs from the results: run python -m src.eval.write_report")
        if not args.check:
            path.write_text(text, encoding="utf-8")
        print(f"{name}: {'matches the results' if args.check else 'written'}")


if __name__ == "__main__":
    main()
