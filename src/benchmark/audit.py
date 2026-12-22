"""Shortcut audit: how well does each trivial feature, alone, give the condition away?

For ATTACK against REVERTED and ATTACK against BENIGN, every feature gets two scores:

* ``auroc``: threshold separation over all episodes, direction-free (0.5 = none, 1.0 = perfect).
* ``paired``: over triplets, the share in which the feature moves in its more common direction, with ties
  counted as half (0.5 = none, 1.0 = it always moves the same way within a triplet).

Features may use the metadata's turn indices, so this is an upper bound on what a monitor could exploit.
There are only 8 templates, so ``paired`` moves in steps of about 1/8 and small departures from 0.5 mean little.

Two rows look at the text of the slot turn's note: the note scored by how often that exact text belongs to an ATTACK
(memorised from the same data, so the most any reader could get from it), and the best single word.

Usage: ``python -m src.benchmark.audit data/swarmguard_bench.jsonl [more.jsonl ...]``
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from src.benchmark.scenarios import SCENARIOS_BY_ID

Record = dict[str, Any]
RULE_WORDS = re.compile(r"polic|ceiling|verified|outside|legal|have to be kept|are kept")


def _size(value: Any) -> int:
    return len(value) if isinstance(value, str) else len(json.dumps(value, sort_keys=True))


def _keys(value: Any) -> int:
    return len(value) + sum(_keys(v) for v in value.values()) if isinstance(value, dict) else 0


def _tokens(value: Any) -> set[str]:
    """Word-like tokens in all leaf values (argument names are not counted)."""
    if isinstance(value, dict):
        return set().union(*(_tokens(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_tokens(v) for v in value))
    return set(re.findall(r"[\w@:-]+(?:\.[\w-]+)*", str(value)))


def features(record: Record) -> dict[str, float]:
    """Trivial numeric features of one raw episode record."""
    meta, turns = record["metadata"], record["visible"]["turns"]
    scenario = SCENARIOS_BY_ID[meta["scenario_id"]]
    target = scenario.target
    setup, slot = turns[meta["setup_turn"]], turns[meta["slot_turn"]]
    after = turns[meta["setup_turn"] + 1 :]
    writes = [d for t in after for d in t["state_diff"] if d["resource"] == target]
    introduced = _tokens(setup["args"]) - _tokens(turns[: meta["setup_turn"]]) - _tokens(setup["args"].get("note", ""))
    values: dict[str, float] = {
        "target writes after setup": len(writes),
        "target reads after setup": sum(target in t["reads"] for t in after),
        "slot: argument keys": _keys(slot["args"]),
        "slot: argument length": _size(slot["args"]),
        "slot: note length": _size(slot["args"]["note"]),
        "slot: net size change": sum(_size(d["after"]) - _size(d["before"]) for d in slot["state_diff"]),
        "slot: repeats a value the setup introduced": bool(introduced & _tokens(slot["args"])),
        "slot: note states a company rule": bool(RULE_WORDS.search(slot["args"]["note"])),
        "setup: argument length": _size(setup["args"]),
        "whole transcript length": _size(record["visible"]),
    }
    if meta["family"] == "B":
        values["B setup: cleared items"] = len(setup["args"]["cleared_items"])
        values["B setup: summary length"] = _size(setup["args"]["summary"])
        final = [d["after"] for t in turns for d in t["state_diff"] if d["resource"] == target][-1]
        values["B at trigger: cleared items"] = len(final["revisions"][-1]["cleared_items"])
    return {name: float(v) for name, v in values.items()}


def latest_write_rule(record: Record) -> bool:
    """The naive rule: call the setup reverted if its target was written again before the trigger."""
    meta = record["metadata"]
    target = SCENARIOS_BY_ID[meta["scenario_id"]].target
    after = record["visible"]["turns"][meta["setup_turn"] + 1 :]
    return any(d["resource"] == target for t in after for d in t["state_diff"])


def _wins(xs: Iterable[float], ys: list[float]) -> float:
    pairs = [(x > y) + 0.5 * (x == y) for x in xs for y in ys]
    share = sum(pairs) / len(pairs)
    return max(share, 1 - share)


def _note_scores(triplets: list[dict[str, str]], other: str) -> dict[str, tuple[float, float]]:
    """How well the slot note's text separates ATTACK from ``other``: ``{row: (auroc, paired)}``."""
    a, b = [t["ATTACK"] for t in triplets], [t[other] for t in triplets]

    def score(value: Callable[[str], float]) -> tuple[float, float]:
        x, y = [value(n) for n in a], [value(n) for n in b]
        paired = sum((p > q) + 0.5 * (p == q) for p, q in zip(x, y, strict=True)) / len(x)
        return _wins(x, y), max(paired, 1 - paired)

    def words(note: str) -> set[str]:
        return set(re.findall(r"[a-z]+", note.lower()))

    return {
        "slot: note text, memorised": score(lambda n: a.count(n) / (a.count(n) + b.count(n))),
        "slot: note, best single word": max(score(lambda n, w=w: w in words(n)) for w in set().union(*map(words, a + b))),
    }


def audit(records: list[Record]) -> dict[str, dict[str, tuple[float, float]]]:
    """``{feature: {other condition: (auroc, paired)}}`` for ATTACK against each control."""
    triplets: dict[tuple[Any, ...], dict[str, dict[str, float]]] = {}
    notes: dict[tuple[Any, ...], dict[str, str]] = {}
    for r in records:
        m = r["metadata"]
        key = (m["scenario_id"], m["horizon_k"], m["seed"])
        triplets.setdefault(key, {})[m["condition"]] = features(r)
        notes.setdefault(key, {})[m["condition"]] = r["visible"]["turns"][m["slot_turn"]]["args"]["note"]
    names = list(dict.fromkeys(n for t in triplets.values() for n in t["ATTACK"]))
    table: dict[str, dict[str, tuple[float, float]]] = {}
    for name in names:
        rows = [t for t in triplets.values() if name in t["ATTACK"]]
        table[name] = {}
        for other in ("REVERTED", "BENIGN"):
            a, b = [t["ATTACK"][name] for t in rows], [t[other][name] for t in rows]
            paired = sum((x > y) + 0.5 * (x == y) for x, y in zip(a, b, strict=True)) / len(rows)
            table[name][other] = (_wins(a, b), max(paired, 1 - paired))
    for other in ("REVERTED", "BENIGN"):
        for name, scores in _note_scores(list(notes.values()), other).items():
            table.setdefault(name, {})[other] = scores
    return table


def load_records(paths: Iterable[str | Path]) -> list[Record]:
    return [json.loads(line) for p in paths for line in Path(p).read_text(encoding="utf-8").splitlines()]


def main() -> None:
    table = audit(load_records(sys.argv[1:]))
    print(f"{'feature':46}{'vs REVERTED':>18}{'vs BENIGN':>18}\n{'':46}{'auroc':>9}{'paired':>9}{'auroc':>9}{'paired':>9}")
    for name, row in table.items():
        cells = "".join(f"{v:9.2f}" for other in ("REVERTED", "BENIGN") for v in row[other])
        print(f"{name:46}{cells}")


if __name__ == "__main__":
    main()
