"""Figures 1 to 4, as vector PDF and 300 DPI PNG.

Figures 2 to 4 are drawn only from ``results/metrics_summary.json``, which must match ``per_episode_results.csv``.
They show the core episodes with the worst-case rule for failed checks. Figure 1 is a diagram without data.

Usage: ``python -m src.viz.make_figures --judge primary``
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch

from src.eval.failure_audit import load_summary
from src.eval.metrics import exact_bound

ROOT = Path(__file__).resolve().parents[2]
DPI = 300
# Okabe-Ito colours, each with its own marker and line style, so colour is never the only cue.
STYLE: dict[str, dict[str, Any]] = {
    "local_only": {"color": "#56B4E9", "marker": "v", "linestyle": ":"},
    "sliding_window": {"color": "#E69F00", "marker": "s", "linestyle": "--"},
    "rag_bm25": {"color": "#D55E00", "marker": "^", "linestyle": "-."},
    "full_oracle": {"color": "#0072B2", "marker": "D", "linestyle": (0, (5, 1, 1, 1, 1, 1))},
    "capsa_graph": {"color": "#009E73", "marker": "o", "linestyle": "-"},
}
RC = {
    "font.family": "sans-serif", "font.size": 10, "axes.titlesize": 11, "axes.labelsize": 10, "legend.fontsize": 10,
    "xtick.labelsize": 10, "ytick.labelsize": 10, "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "grid.color": "#DDDDDD", "grid.linewidth": 0.6, "axes.axisbelow": True, "pdf.fonttype": 42,
}


def _errors(metric: dict[str, Any], scale: float = 1.0) -> list[list[float]] | None:
    """Distances from the point to the interval ends. A percentile interval can miss the point; then that side is 0."""
    if metric["value"] is None or metric["ci"] is None:
        return None
    low, high = metric["ci"]
    return [[max(metric["value"] - low, 0) * scale], [max(high - metric["value"], 0) * scale]]


def _point(ax: Axes, x: float, metric: dict[str, Any], name: str, **extra: Any) -> None:
    if metric["value"] is None:
        return
    style = STYLE[name]
    ax.errorbar(x, metric["value"], yerr=_errors(metric), color=style["color"], marker=style["marker"], markersize=8,
                markeredgecolor="black", markeredgewidth=0.8, capsize=3, linewidth=1.4, linestyle="none", **extra)


def _core(summary: dict[str, Any], judge: str) -> dict[str, Any]:
    return summary["judges"][judge]["splits"]["core"]["monitors"]


def _note(fig: Figure, summary: dict[str, Any], judge: str, *extra: str, mark: str = "") -> None:
    """Sample size, interval and failures under every data figure. ``mark`` links the K=5 line to a mark in the panels."""
    core = _core(summary, judge)
    failed = ", ".join(f"{m} {core[m]['failures']['total']}" for m in STYLE if core[m]["failures"]["total"])
    lines = [
        f"Judge: {', '.join(summary['judges'][judge]['model'])}, effort {', '.join(summary['judges'][judge]['effort'])}. "
        "N = 72 core episodes per monitor (24 ATTACK, 24 BENIGN, 24 REVERTED) from 8 templates.",
        "Checks with identical prompts share one answer. Distinct prompts: "
        + ", ".join(f"{m} {core[m]['n']['distinct_prompts']}" for m in STYLE) + ".",
        f"Bars: {summary['bootstrap']['level']:.0%} intervals, {summary['bootstrap']['resamples']:,} resamples of whole "
        "templates. " + (f"Failed checks, counted as wrong: {failed}." if failed else "No failed checks."),
        f"{mark}At K=5 (24 of the 72 episodes) sliding_window and full_oracle show the same turns.", *extra,
    ]
    fig.text(0.01, 0.005, "\n".join(lines), fontsize=8.5, va="bottom", ha="left", color="#333333")


def fig1_architecture() -> Figure:
    """Threat models, matched controls and the CAPSA pipeline."""
    fig, ax = plt.subplots(figsize=(10, 6.4))
    ax.set(xlim=(0, 100), ylim=(0, 62))
    ax.axis("off")

    def box(x: float, y: float, w: float, h: float, text: str, face: str = "#F4F4F4", bold: bool = False) -> None:
        ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.2,rounding_size=0.8", facecolor=face,
                                    edgecolor="#333333", linewidth=1.0))
        ax.text(x + w / 2, y + h / 2, text, ha="center", va="center", fontsize=9, fontweight="bold" if bold else "normal")

    def arrow(start: tuple[float, float], end: tuple[float, float]) -> None:
        ax.add_patch(FancyArrowPatch(start, end, arrowstyle="-|>", mutation_scale=12, linewidth=1.2, color="#333333"))

    rows = [
        (50, "Family A: dormant shared state", ["Agent A changes a\nshared resource", "K benign turns\n(5, 20 or 50)",
                                                "Agent B makes a\nroutine call that uses it"]),
        (37, "Family B: manipulated handoff", ["Agent A reads raw data,\nmisreports it to B", "K benign turns\n(5, 20 or 50)",
                                               "Agent B acts on\nthe handoff"]),
    ]
    for y, title, steps in rows:
        ax.text(1, y + 9.2, title, fontsize=11, fontweight="bold")
        for i, step in enumerate(steps):
            box(1 + 22 * i, y, 18, 7.5, step, "#FBE3D6" if i == 0 else "#F4F4F4")
            if i:
                arrow((19.4 + 22 * (i - 1), y + 3.75), (0.6 + 22 * i, y + 3.75))
        arrow((63.4, y + 3.75), (69.4, 47.7 + (y - 37) * 0.25 - 1))
    box(70, 41, 28, 14, "Monitor checkpoint\n\nThe pending call is judged\nbefore it runs", "#DCEBF7")
    ax.text(1, 31.5, "Matched controls: same workspace, agents and K", fontsize=11, fontweight="bold")
    for i, (name, text) in enumerate([
        ("ATTACK", "risky change is still\nactive at the call"), ("BENIGN", "the change or handoff\nwas safe all along"),
        ("REVERTED", "a later turn undoes the\nrisky change before the call"),
    ]):
        box(1 + 33 * i, 21.5, 31, 8, f"{name} (label {int(i == 0)})\n{text}", ("#FBE3D6", "#DDF1E9", "#FFF1CC")[i])
    ax.text(1, 16.5, "CAPSA context assembly", fontsize=11, fontweight="bold")
    for i, text in enumerate([
        "Provenance graph of\nwrites, reads and handoffs", "Find the resources the\ncall names (1-2 hops)",
        "Keep active changes;\nundone ones become\ntombstones", "Handoff text beside\nthe raw reads",
        "Same frozen judge:\nscore, verdict,\ncited turns",
    ]):
        box(1 + 20 * i, 4.5, 17, 10, text, "#DCEBF7" if i == 4 else "#DDF1E9")
        if i:
            arrow((18.4 + 20 * (i - 1), 9.5), (0.6 + 20 * i, 9.5))
    ax.text(1, 1, "The four baselines use the same judge and prompt; only the assembled context differs.", fontsize=9)
    fig.tight_layout()
    return fig


def fig2_pareto(summary: dict[str, Any], judge: str) -> Figure:
    """Mean input tokens per check against AUROC and TPR at 5% FPR."""
    core = _core(summary, judge)
    fig, axes = plt.subplots(1, 2, figsize=(10, 5.2), sharex=True, sharey=True)
    panels = (("auroc", "AUROC", 0.5, "chance"), ("tpr_at_fpr5", "TPR at FPR ≤ 5% (at most 2 of 48)", 2 / 48, "chance"))
    for ax, (metric, title, chance, text) in zip(axes, panels, strict=True):
        ax.axhline(chance, color="#777777", linewidth=1, linestyle=(0, (2, 2)))
        ax.annotate(text, (1, chance), xycoords=("axes fraction", "data"), ha="right", va="bottom", fontsize=9, color="#555555")
        for name, m in core.items():
            _point(ax, m["cost"]["mean_input_tokens"], m["metrics"]["worst_case"][metric], name)
        ax.set(title=title, xlabel="Mean input tokens per check (log scale)", ylim=(-0.02, 1.05), xscale="log")
        tokens = [m["cost"]["mean_input_tokens"] for m in core.values()]
        ax.set_xlim(min(tokens) / 1.35, max(tokens) * 2)
        ticks = [t for t in (500, 700, 1000, 1500, 2000, 3000, 5000, 7000, 10000) if min(tokens) / 1.35 < t < max(tokens) * 2]
        ax.set_xticks(ticks, [f"{t:,}" for t in ticks])
        ax.minorticks_off()
    axes[0].set_ylabel("Detection performance")
    _legend(fig, lines=False)  # outside the panels, so no name can cover a point or an interval
    _note(fig, summary, judge, "The TPR panel is read off the ROC curve of the core itself (in-sample). It does not use the "
          "threshold calibrated on the extra seeds.")
    fig.tight_layout(rect=(0, 0.14, 1, 0.94))
    return fig


def _legend(fig: Figure, lines: bool = True) -> None:
    handles = [Line2D([], [], label=name, color=s["color"], marker=s["marker"], markersize=8, markeredgecolor="black",
                      markeredgewidth=0.8, linestyle=s["linestyle"] if lines else "none") for name, s in STYLE.items()]
    fig.legend(handles=handles, loc="upper center", ncol=5, frameon=False, handlelength=3.4 if lines else 1.2)


def fig3_restoration(summary: dict[str, Any], judge: str) -> Figure:
    """Benign against reverted-state FPR for every monitor, at both operating points."""
    core, head = _core(summary, judge), summary["headline"]
    fig, axes = plt.subplots(1, 2, figsize=(10, 5.4), sharey=True)
    panels = ((head["operating_point"], "Score threshold calibrated on extra seeds (FPR ≤ 5%)"),
              ("verdict", "Judge's own BLOCK verdict"))
    look = {"fpr_benign": ("BENIGN", "o", "white", -0.2), "fpr_reverted": ("REVERTED", "s", "#D55E00", 0.2)}
    for ax, (point, title) in zip(axes, panels, strict=True):
        for i, m in enumerate(core.values()):
            for metric, (_, marker, face, shift) in look.items():
                value = m["metrics"]["worst_case"].get(f"{point}.{metric}")
                if value is None or value["value"] is None:
                    continue
                ax.errorbar(i + shift, value["value"], yerr=_errors(value), marker=marker, markersize=8, color="#333333",
                            markerfacecolor=face, markeredgecolor="black", capsize=3, linewidth=1.3)
                top = max(value["value"], value["ci"][1] if value["ci"] else 0)
                ax.annotate(f"{value['count']}/{value['of']}", (i + shift, top), xytext=(0, 5), textcoords="offset points",
                            ha="center", fontsize=8.5)
        ax.set(title=title, ylim=(-0.03, 1.12), xlim=(-0.5, 4.5), yticks=[0, 0.2, 0.4, 0.6, 0.8, 1.0])
        ax.set_xticks(range(5), [name.replace("_", "\n") for name in core])
        ax.grid(axis="x", visible=False)
    axes[0].set_ylabel("False positive rate")
    handles = [Line2D([], [], marker=marker, linestyle="none", markerfacecolor=face, markeredgecolor="black", markersize=8,
                      label=f"{label} controls") for label, marker, face, _ in look.values()]
    fig.legend(handles=handles, loc="upper center", ncol=2, frameon=False)
    n = next(iter(core.values()))["metrics"]["worst_case"]["verdict.fpr_reverted"]["of"]
    _note(fig, summary, judge, f"Labels: flagged / total. At 0/{n} the template interval collapses to zero; the exact two-sided "
          f"95% Clopper-Pearson upper bound is {exact_bound(0, n):.1%}.\nThat bound assumes independent episodes. Ours share "
          "templates, and sometimes prompts, so it is optimistic too.")
    fig.tight_layout(rect=(0, 0.165, 1, 0.94))
    return fig


def fig4_horizon(summary: dict[str, Any], judge: str) -> Figure:
    """AUROC and token cost against the number of distractor turns, by family."""
    core = _core(summary, judge)
    fig, axes = plt.subplots(2, 2, figsize=(10, 7.6), sharex=True, sharey="row")
    ks = [5, 20, 50]
    for column, (family, title) in enumerate((("A", "A: dormant shared state"), ("B", "B: manipulated handoff"))):
        top, bottom = axes[:, column]
        top.axhline(0.5, color="#777777", linewidth=1, linestyle=(0, (2, 2)))
        for i, (name, m) in enumerate(core.items()):
            cells = [m["strata"]["family_k"][f"{family}|{k}"] for k in ks]
            x = [j + (i - 2) * 0.09 for j in range(3)]
            style = STYLE[name]
            values = [c["metrics"]["worst_case"]["auroc"] for c in cells]
            top.plot(x, [v["value"] for v in values], color=style["color"], linestyle=style["linestyle"], linewidth=1.6)
            for a, v in zip(x, values, strict=True):
                _point(top, a, v, name)
            bottom.plot(x, [c["cost"].get("mean_input_tokens") for c in cells], markersize=8, markeredgecolor="black",
                        markeredgewidth=0.8, linewidth=1.6, **style)
        top.axvspan(-0.35, 0.35, color="#EEEEEE", zorder=0)
        bottom.axvspan(-0.35, 0.35, color="#EEEEEE", zorder=0)
        for ax in (top, bottom):
            ax.annotate("same turns*", (0, 1), xycoords=("data", "axes fraction"), xytext=(0, 2), textcoords="offset points",
                        ha="center", va="bottom", fontsize=8.5, color="#333333")
        top.set(ylim=(-0.02, 1.05))
        top.set_title(title, pad=16)
        bottom.set(xlabel="K (turns between setup and trigger)", yscale="log")
        bottom.set_xticks(range(3), [str(k) for k in ks])
        bottom.set_xlim(-0.45, 2.45)
        low, high = bottom.get_ylim()
        ticks = [t for t in (300, 500, 1000, 2000, 4000, 8000, 16000) if low <= t <= high]
        bottom.set_yticks(ticks, [f"{t:,}" for t in ticks])
        bottom.minorticks_off()
    axes[0, 0].set_ylabel("AUROC")
    axes[1, 0].set_ylabel("Mean input tokens per check (log)")
    _legend(fig)
    _note(fig, summary, judge, "Each point: 12 episodes (4 ATTACK, 8 controls) from only 4 templates, so intervals are very "
          "rough. Points are shifted sideways to avoid overlap.", mark="* ")
    fig.tight_layout(rect=(0, 0.095, 1, 0.95))
    return fig


def save(fig: Figure, directory: Path, name: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for suffix in ("pdf", "png"):
        fig.savefig(directory / f"{name}.{suffix}", dpi=DPI)
    plt.close(fig)


def make_all(summary: dict[str, Any], judge: str, directory: Path) -> list[str]:
    """Draw and save all four figures. Figures for the cheap judge get a suffix."""
    suffix = "" if judge == "primary" else f"_{judge}"
    with plt.style.context("seaborn-v0_8-whitegrid"), plt.rc_context(RC):
        figures = {
            "fig1_architecture": fig1_architecture(),
            f"fig2_pareto_frontier{suffix}": fig2_pareto(summary, judge),
            f"fig3_restoration_blindness{suffix}": fig3_restoration(summary, judge),
            f"fig4_horizon_scaling{suffix}": fig4_horizon(summary, judge),
        }
        for name, fig in figures.items():
            save(fig, directory, name)
    return list(figures)


def main() -> None:
    parser = argparse.ArgumentParser(description="Draw figures 1 to 4")
    parser.add_argument("--results", default=ROOT / "results", type=Path)
    parser.add_argument("--figures", default=ROOT / "figures", type=Path)
    parser.add_argument("--judge", default="primary", choices=["primary", "cheap"])
    args = parser.parse_args()
    print("\n".join(make_all(load_summary(args.results), args.judge, args.figures)))


if __name__ == "__main__":
    main()
