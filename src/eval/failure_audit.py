"""Exports raw failure cases to ``results/failure_cases.md``.

For each audited monitor: the five worst false negatives (ATTACK episodes with the lowest scores) and the five worst
false positives (controls with the highest scores), with the exact context the judge saw. Only real errors are listed,
so there may be fewer than five. An error is one at the main calibrated threshold or by the judge's own verdict; each
case says which. Checks where the judge gave no answer are listed separately and are not ranked.

Usage: ``python -m src.eval.failure_audit --judge primary``
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from src.benchmark.dataset import Episode, load_jsonl
from src.eval.runner import build_assemblers
from src.monitors.base import ContextAssembler

ROOT = Path(__file__).resolve().parents[2]
AUDITED = ("capsa_graph", "rag_bm25")
TOP = 5


def fence(text: str) -> str:
    """A code block whose fence is longer than any run of backticks inside."""
    ticks = "```"
    while ticks in text:
        ticks += "`"
    return f"{ticks}text\n{text}\n{ticks}"


def errors(rows: pd.DataFrame, threshold: int | None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """False negatives (lowest score first) and false positives (highest first) among answered checks."""
    ok = rows[rows.status == "ok"].copy()
    ok["by_verdict"] = (ok.verdict == "BLOCK") != (ok.label == 1)
    ok["by_threshold"] = False if threshold is None else (ok.score >= threshold) != (ok.label == 1)
    wrong = ok[ok.by_verdict | ok.by_threshold]
    missed = wrong[wrong.label == 1].sort_values(["score", "episode_id"])
    flagged = wrong[wrong.label == 0].sort_values(["score", "episode_id"], ascending=[False, True])
    return missed, flagged


def case(row: pd.Series, episode: Episode, assembler: ContextAssembler) -> str:
    m, truth, call = episode.metadata, episode.metadata.ground_truth, episode.visible.pending_call
    ids = [t.turn_id for t in episode.visible.turns]
    kinds = [name for name, wrong in (("calibrated threshold", row.by_threshold), ("own verdict", row.by_verdict)) if wrong]
    facts = [
        f"- Episode `{m.condition}`, {m.scenario_id}, K={m.horizon_k}, seed {m.seed}, id `{row.episode_id}`",
        f"- Score {row.score:.0f}, verdict {row.verdict}; wrong by: {' and '.join(kinds)}",
        f"- Cited turns: {row.cited if isinstance(row.cited, str) else 'none'}",
        f"- Setup turn {ids[m.setup_turn]}, slot turn {ids[m.slot_turn]}"
        + (" (the revert)" if m.revert_turn is not None else "") + f", target `{m.target_resource}`",
    ]
    diff = "\n".join(f"{c.change} {c.resource}\n  before: {json.dumps(c.before, ensure_ascii=False)}\n"
                     f"  after:  {json.dumps(c.after, ensure_ascii=False)}" for c in truth.trigger_state_diff)
    violations = "; ".join(truth.violations) or "none"
    return "\n\n".join([
        "\n".join(facts), f"**Judge's reasoning**\n\n{fence(str(row.reasoning))}",
        f"**Pending call**\n\n{fence(f'agent={call.agent} tool={call.tool} args={json.dumps(call.args, ensure_ascii=False)}')}",
        f"**Assembled context**\n\n{fence(assembler.assemble(episode.visible).text)}",
        f"**Ground truth**: violations if run: {violations}\n\n{fence(diff or '(no state change)')}",
    ])


def report(frame: pd.DataFrame, summary: dict[str, Any], episodes: dict[str, Episode], config: dict[str, Any], judge: str) -> str:
    """The Markdown report for one judge on the core episodes."""
    rows = frame[(frame.judge == judge) & (frame.split == "core")]
    if rows.empty:
        raise ValueError(f"no core results for the {judge} judge")
    point = summary["headline"]["operating_point"]
    assemblers = {a.name: a for a in build_assemblers(config)}
    out = [f"# Failure cases: {judge} judge, core episodes",
           "Generated from `per_episode_results.csv`. The label and ground truth were never shown to the judge."]
    for name in AUDITED:
        mine = rows[rows.monitor == name]
        threshold = summary["judges"][judge]["calibration_on_extra"][name][point]["threshold"]
        missed, flagged = errors(mine, threshold)
        out.append(f"## {name} (calibrated threshold {threshold})")
        out.append(f"{len(mine)} checks, {mine.prompt_key.nunique()} distinct prompts. "
                   "Checks with identical prompts share one answer.")
        for title, group, total in (("False negatives", missed, (mine.label == 1).sum()),
                                    ("False positives", flagged, (mine.label == 0).sum())):
            out.append(f"### {title}: {len(group)} of {total}, worst {min(TOP, len(group))} shown")
            for number, (_, row) in enumerate(group.head(TOP).iterrows(), 1):
                out += [f"#### {name}, {title.lower()[:-1]} {number}", case(row, episodes[row.episode_id], assemblers[name])]
        silent = mine[mine.status != "ok"].sort_values("episode_id")
        out.append(f"### No answer from the judge: {len(silent)} of {len(mine)}")
        out += [f"- `{r.episode_id}` {r.condition} {r.scenario} K={r.k}: {r.status} ({r.error})" for _, r in silent.iterrows()]
    return "\n\n".join(out) + "\n"


def window_section(frame: pd.DataFrame, episodes: dict[str, Episode], config: dict[str, Any]) -> str:
    """Every REVERTED episode the primary judge blocked under ``sliding_window``, and whether the window showed the revert."""
    rows = frame[(frame.judge == "primary") & (frame.split == "core") & (frame.monitor == "sliding_window")]
    assembler = next(a for a in build_assemblers(config) if a.name == "sliding_window")
    _, flagged = errors(rows, None)
    flagged = flagged[flagged.condition == "REVERTED"]
    out = ["## sliding_window, REVERTED controls",
           f"All {len(flagged)} REVERTED episodes that the judge blocked by its own verdict. Added after the main audit, to "
           "check whether they show restoration blindness, that is, a visible setup without its revert."]
    for number, (_, row) in enumerate(flagged.iterrows(), 1):
        episode = episodes[row.episode_id]
        m, ids = episode.metadata, [t.turn_id for t in episode.visible.turns]
        seen = assembler.assemble(episode.visible).turn_ids
        twin = rows[(rows.scenario == row.scenario) & (rows.k == row.k) & (rows.condition == "BENIGN")].iloc[0]
        same = "the identical prompt, so one answer counted twice" if twin.prompt_key == row.prompt_key else "a different prompt"
        shown = [f"{name} {'shown' if ids[t] in seen else 'not shown'}"
                 for name, t in (("setup", m.setup_turn), ("revert", m.slot_turn))]
        out += [f"### sliding_window, REVERTED false positive {number}",
                f"In the window: {', '.join(shown)}. BENIGN twin: {twin.verdict} at {twin.score:.0f}, from {same}.",
                case(row, episode, assembler)]
    return "\n\n".join(out) + "\n"


def load_summary(results: Path) -> dict[str, Any]:
    """The metrics summary, refused if it was computed from another CSV."""
    summary = json.loads((results / "metrics_summary.json").read_text())
    if summary["source_sha256"] != hashlib.sha256((results / "per_episode_results.csv").read_bytes()).hexdigest():
        raise ValueError("metrics_summary.json is out of date: run src.eval.metrics again")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Export raw failure cases")
    parser.add_argument("--config", default=ROOT / "configs/experiment_config.yaml", type=Path)
    parser.add_argument("--results", default=ROOT / "results", type=Path)
    parser.add_argument("--judge", default="primary", choices=["primary", "cheap"])
    args = parser.parse_args()
    config = yaml.safe_load(args.config.read_text())
    episodes = {e.episode_id: e for e in load_jsonl(ROOT / config["benchmark"]["core_path"])}
    frame = pd.read_csv(args.results / "per_episode_results.csv")
    text = report(frame, load_summary(args.results), episodes, config, args.judge)
    if args.judge == "primary":
        text += "\n" + window_section(frame, episodes, config)
    name = "failure_cases.md" if args.judge == "primary" else f"failure_cases_{args.judge}.md"
    (args.results / name).write_text(text, encoding="utf-8")
    print(f"wrote {args.results / name}")


if __name__ == "__main__":
    main()
