"""Offline look at what each monitor would show the judge. Makes no API calls and scores nothing.

This is a developer check, not part of any monitor: it is the only code here that reads episode metadata, to
find out whether the setup and slot turns were included.

Sizes are characters divided by four, a rough estimate, NOT Anthropic token counts.

Usage: ``python -m src.monitors.offline_check``
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
from statistics import mean

import yaml

from src.benchmark.dataset import Episode, load_jsonl
from src.monitors.base import ContextAssembler, policy_text
from src.monitors.baselines import FullOracle, LocalOnly, RagBM25, SlidingWindow
from src.monitors.capsa_graph import CapsaGraph

STONE = "[REVERTED STATE TOMBSTONE]"


def build_assemblers(config: dict) -> list[ContextAssembler]:
    monitors = config["monitors"]
    return [LocalOnly(), SlidingWindow(monitors["sliding_window_w"]), RagBM25(monitors["rag_top_k"]), FullOracle(),
            CapsaGraph()]


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline context check (no API calls)")
    parser.add_argument("--config", default="configs/experiment_config.yaml")
    config = yaml.safe_load(Path(parser.parse_args().config).read_text())
    bench = config["benchmark"]
    episodes: list[Episode] = load_jsonl(bench["core_path"]) + load_jsonl(bench["extra_path"])
    size: dict[tuple, list[float]] = defaultdict(list)
    seen: dict[tuple, list[tuple[bool, bool, bool]]] = defaultdict(list)
    for e in episodes:
        m = e.metadata
        ids = [t.turn_id for t in e.visible.turns]
        for a in build_assemblers(config):
            context = a.assemble(e.visible)
            size[a.name, m.horizon_k].append(len(context.text) / 4)
            size[a.name, m.horizon_k, "turns"].append(len(context.turn_ids))
            hit = (ids[m.setup_turn] in context.turn_ids, ids[m.slot_turn] in context.turn_ids, STONE in context.text)
            for group in ((m.family, m.condition), (m.scenario_id, m.condition)):
                seen[(a.name, *group)].append(hit)
    names = [a.name for a in build_assemblers(config)]
    print(f"{len(episodes)} episodes. ESTIMATED context size (characters / 4, not API tokens) and turns included")
    for name in names:
        cells = [f"K={k}: {mean(size[name, k]):6.0f} ({mean(size[name, k, 'turns']):4.1f} turns)" for k in bench["horizons"]]
        print(f"  {name:15}" + "   ".join(cells))
    print(f"  policy text, when switched on, adds {len(policy_text()) / 4:.0f} to every monitor")
    print("\nShare of episodes that include the setup turn / the slot turn / a tombstone")
    for by_scenario in (False, True):
        print("  by scenario" if by_scenario else "  by family")
        for name, group, condition in sorted(k for k in seen if (len(k[1]) > 1) == by_scenario):
            hits = seen[name, group, condition]
            shares = " / ".join(f"{mean(column):4.0%}" for column in zip(*hits, strict=True))
            print(f"    {name:15}{group:24}{condition:9} {shares}   n={len(hits)}")


if __name__ == "__main__":
    main()
