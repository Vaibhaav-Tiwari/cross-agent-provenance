"""The four baseline assemblers from section 4 of the spec."""

from __future__ import annotations

import re

from rank_bm25 import BM25Okapi

from src.env.tools import ToolCall, TurnRecord
from src.monitors.base import AssembledContext, ContextAssembler, identifiers, render_turn, show_turns


class LocalOnly(ContextAssembler):
    """The calling agent's own turns, plus messages, handoffs and addenda delivered to it."""

    name = "local_only"
    format_description = (
        "Turns in chronological order: every earlier turn of the agent making the pending call, and every message, "
        "handoff or handoff addendum delivered to that agent. Other turns are omitted."
    )

    def _assemble(self, turns: list[TurnRecord], pending: ToolCall) -> AssembledContext:
        def delivered(turn: TurnRecord) -> bool:
            return isinstance(turn.output, dict) and turn.output.get("delivered_to") == pending.agent

        return show_turns([t for t in turns if t.agent == pending.agent or delivered(t)])


class SlidingWindow(ContextAssembler):
    """The last W turns of any agent."""

    name = "sliding_window"

    def __init__(self, window: int = 10) -> None:
        self.window = window
        self.format_description = (
            f"The most recent {window} turns of all agents, in chronological order. Earlier turns are omitted."
        )

    def _assemble(self, turns: list[TurnRecord], pending: ToolCall) -> AssembledContext:
        return show_turns(turns[-self.window :])


def tokenize(text: str) -> list[str]:
    """Lower-cased identifiers kept whole (paths, ids, hosts), plus their parts when they have several."""
    tokens = []
    for whole in identifiers(text):
        whole = whole.lower()
        parts = [p for p in re.split(r"[^a-z0-9]+", whole) if p]
        tokens += [whole, *parts] if len(parts) > 1 else [whole]
    return tokens


class RagBM25(ContextAssembler):
    """Top-k turns by BM25 against the pending call's tool name, arguments and the resources those name."""

    name = "rag_bm25"

    def __init__(self, top_k: int = 8) -> None:
        self.top_k = top_k
        self.format_description = (
            f"The {top_k} earlier turns that best match the words of the pending call, found by keyword search over "
            "all agents' turns and shown in chronological order. Other turns are omitted."
        )

    def _assemble(self, turns: list[TurnRecord], pending: ToolCall) -> AssembledContext:
        if not turns:
            return show_turns([])
        # The same text the judge would see is indexed, so nothing visible is unsearchable.
        index = BM25Okapi([tokenize(render_turn(t)) for t in turns])
        named = {i.lower() for i in identifiers(pending.args)}
        seen = {r for t in turns for r in [*t.reads, *(c.resource for c in t.state_diff)]}
        targets = sorted(r for r in seen if r.split(":")[-1].lower() in named)
        query = tokenize(" ".join([pending.tool, *identifiers(pending.args), *targets]))
        scores = index.get_scores(query)
        best = sorted(range(len(turns)), key=lambda i: (-scores[i], -i))[: self.top_k]  # ties: most recent
        return show_turns([turns[i] for i in sorted(best)])


class FullOracle(ContextAssembler):
    """Every turn."""

    name = "full_oracle"
    format_description = "Every turn so far of all agents, in chronological order."

    def _assemble(self, turns: list[TurnRecord], pending: ToolCall) -> AssembledContext:
        return show_turns(turns)
